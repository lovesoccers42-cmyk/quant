# -*- coding: utf-8 -*-
"""perf.py 오프라인 점검 — 수익률 계산이 입금을 수익으로 세지 않는지.

    python tools/test_perf.py

여기서 잡으려는 사고
  · 분할 진입 중 입금이 수익으로 잡히는 것 (가장 위험 — 전략이 망가져도
    수익률이 올라가 보입니다)
  · 체결가 없는 주문(미체결)이 현금흐름·평단에 섞이는 것
  · 원가를 모르는 종목의 손익을 0이나 현재가로 채우는 것
  · 벤치마크 정의가 백테스트와 달라지는 것
"""
import os
import sys
from datetime import date

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import backtest  # noqa: E402
import perf  # noqa: E402

FAIL = 0


def check(cond: bool, msg: str) -> None:
    global FAIL
    print(("[OK ] " if cond else "[실패] ") + msg)
    if not cond:
        FAIL += 1


D = pd.date_range("2026-10-05", "2026-10-16", freq="B")


def mk_price(spec: dict) -> pd.DataFrame:
    """{종목코드: [종가...]} → 주가 긴 표."""
    rows = []
    for code, series in spec.items():
        for d, p in zip(D, series):
            rows.append({"날짜": d, "종목코드": code, "종가": float(p)})
    return pd.DataFrame(rows)


print("\n[벤치마크 정의]")
check(perf.INDEX_N == backtest.INDEX_N,
      f"지수 벤치마크 종목 수가 백테스트와 같음 ({perf.INDEX_N})")

# ── 핵심: 입금을 수익으로 세지 않는가 ───────────────────────────────
print("\n[시간가중수익률 — 입금과 수익 분리]")
# 주가는 10일 내내 10,000원 그대로입니다. 수익은 정확히 0이어야 합니다.
# 그런데 중간에 100주를 더 삽니다(= 100만원 입금). 평가액은 100만 → 200만으로
# 두 배가 되지만, 수익률이 100%로 찍히면 그게 바로 사고입니다.
px = perf.price_pivot(mk_price({"000100": [10000] * len(D)}))
log = pd.DataFrame([
    {"기준일": D[0], "계좌": "alt", "종목코드": "000100", "종목명": "가",
     "평가금액": 1_000_000, "수량": 100},
    {"기준일": D[3], "계좌": "alt", "종목코드": "000100", "종목명": "가",
     "평가금액": 2_000_000, "수량": 200},
])
trades = pd.DataFrame([
    {"기준일": D[3], "계좌": "alt", "구분": "매수", "종목코드": "000100",
     "종목명": "가", "체결가": 10000.0, "체결수량": 100.0, "체결일": D[3]},
])
pos = perf.positions_timeline(log, "alt", px)
val = perf.daily_value(pos, px, end=D[-1])
check(abs(val.iloc[0] - 1_000_000) < 1 and abs(val.iloc[-1] - 2_000_000) < 1,
      f"평가액이 100만 → 200만 ({val.iloc[0]:,.0f} → {val.iloc[-1]:,.0f})")

flows = perf.net_flows(trades, "alt")
check(abs(flows.sum() - 1_000_000) < 1, f"순입금 100만 인식 ({flows.sum():,.0f})")

t = perf.twr(val, flows)
check(abs(t["누적"].iloc[-1] - 1.0) < 1e-9,
      f"주가가 그대로면 수익률 0% — 입금을 수익으로 세지 않음 "
      f"(누적 {t['누적'].iloc[-1]:.6f})")
# 입금을 안 걷어내면 어떻게 되는지도 확인합니다 (이 값이 나오면 버그)
naive = perf.twr(val, None)
check(abs(naive["누적"].iloc[-1] - 2.0) < 1e-9,
      f"입금을 안 빼면 100%로 잘못 나옴 ({naive['누적'].iloc[-1]:.2f}배) "
      f"— 그래서 flows가 필수입니다")

print("\n[실제 수익은 제대로 잡히는가]")
# 주가가 10,000 → 11,000 (+10%), 중간 입금 있음 → 수익률은 10%여야 합니다
ramp = np.linspace(10000, 11000, len(D))
px2 = perf.price_pivot(mk_price({"000100": ramp}))
log2 = pd.DataFrame([
    {"기준일": D[0], "계좌": "alt", "종목코드": "000100", "종목명": "가",
     "평가금액": ramp[0] * 100, "수량": 100},
    {"기준일": D[3], "계좌": "alt", "종목코드": "000100", "종목명": "가",
     "평가금액": ramp[3] * 200, "수량": 200},
])
tr2 = pd.DataFrame([
    {"기준일": D[3], "계좌": "alt", "구분": "매수", "종목코드": "000100",
     "종목명": "가", "체결가": float(ramp[3]), "체결수량": 100.0, "체결일": D[3]},
])
v2 = perf.daily_value(perf.positions_timeline(log2, "alt", px2), px2, end=D[-1])
t2 = perf.twr(v2, perf.net_flows(tr2, "alt"))
got = t2["누적"].iloc[-1] - 1
check(abs(got - 0.10) < 0.002,
      f"주가 +10% · 중간 입금 있어도 수익률 +{got:.2%}")

print("\n[미체결은 현금흐름이 아니다]")
tr3 = pd.concat([tr2, pd.DataFrame([
    # 체결가·체결수량이 빈 행 = 안 일어난 거래
    {"기준일": D[3], "계좌": "alt", "구분": "매도", "종목코드": "999999",
     "종목명": "없는종목", "체결가": np.nan, "체결수량": np.nan,
     "체결일": pd.NaT},
])], ignore_index=True)
check(abs(perf.net_flows(tr3, "alt").sum()
          - perf.net_flows(tr2, "alt").sum()) < 1,
      "체결가 없는 주문은 현금흐름에서 제외")

print("\n[수량 칸이 비어 있어도]")
log4 = pd.DataFrame([
    {"기준일": D[0], "계좌": "main", "종목코드": "000100", "종목명": "가",
     "평가금액": 1_000_000, "수량": np.nan},
])
p4 = perf.positions_timeline(log4, "main", px)
check(abs(float(p4.iloc[0, 0]) - 100) < 1e-6,
      f"평가금액 ÷ 종가로 수량 역산 ({float(p4.iloc[0, 0]):.0f}주)")

print("\n[종목별 손익 — 모르는 원가를 채우지 않는다]")
log5 = pd.DataFrame([
    {"기준일": D[-1], "계좌": "main", "종목코드": "000100", "종목명": "산것",
     "평가금액": ramp[-1] * 100, "수량": 100},
    {"기준일": D[-1], "계좌": "main", "종목코드": "000200", "종목명": "원래있던것",
     "평가금액": 500_000, "수량": 50},
])
px5 = perf.price_pivot(mk_price({"000100": ramp, "000200": [10000] * len(D)}))
tr5 = pd.DataFrame([
    {"기준일": D[0], "계좌": "main", "구분": "매수", "종목코드": "000100",
     "종목명": "산것", "체결가": 10000.0, "체결수량": 100.0, "체결일": D[0]},
])
pnl = perf.position_pnl(tr5, log5, px5, "main")
bought = pnl[pnl["종목코드"] == "000100"].iloc[0]
legacy = pnl[pnl["종목코드"] == "000200"].iloc[0]
check(abs(bought["평단"] - 10000) < 1 and bought["원가출처"] == "원장",
      f"원장에 체결이 있으면 평단이 나옴 ({bought['평단']:,.0f}원)")
check(abs(bought["손익"] - (ramp[-1] - 10000) * 100) < 1,
      f"손익 = (현재가 - 평단) × 수량 ({bought['손익']:,.0f}원)")
check(legacy["원가출처"] == "원가미상" and pd.isna(legacy["손익"]),
      "원가를 모르면 손익을 비움 — 0이나 현재가로 채우지 않음")
cb = pd.Series({"000200": 9_000.0})
pnl2 = perf.position_pnl(tr5, log5, px5, "main", cost_basis=cb)
row = pnl2[pnl2["종목코드"] == "000200"].iloc[0]
check(row["원가출처"] == "입력" and abs(row["손익"] - 1000 * 50) < 1,
      f"매입단가를 넣어주면 손익이 나옴 ({row['손익']:,.0f}원)")

print("\n[평단 기준 수익률 — 첫 주에도 숫자가 나와야 한다]")
cb = perf.cost_basis_return(pnl)
# pnl: 000100 100주 평단 10,000 → 현재가 ramp[-1]; 000200은 원가미상
exp_cost = 10000 * 100
exp_pl = (ramp[-1] - 10000) * 100
check(cb and abs(cb["원금"] - exp_cost) < 1 and abs(cb["손익"] - exp_pl) < 1,
      f"원가 아는 종목만으로 계산 (원금 {cb.get('원금', 0):,.0f} · "
      f"손익 {cb.get('손익', 0):,.0f})")
check(abs(cb["수익률"] - exp_pl / exp_cost) < 1e-9,
      f"평단 기준 수익률 {cb['수익률']:+.2%}")
check(perf.cost_basis_return(pd.DataFrame()) == {},
      "보유가 없으면 빈 결과")
_nocost = pnl[pnl["원가출처"] == "원가미상"]
check(perf.cost_basis_return(_nocost) == {},
      "원가를 전부 모르면 빈 결과 — 0%로 속이지 않음")

print("\n[지수 벤치마크]")
# 시총 큰 종목이 +20%, 작은 종목이 -20%. 시총가중이면 결과는 +20%에 가깝고,
# 동일가중으로 떨어졌다면 0%에 가깝습니다.
big = np.linspace(10000, 12000, len(D))
small = np.linspace(10000, 8000, len(D))
pxb = perf.price_pivot(mk_price({"000100": big, "000200": small}))
tk = pd.DataFrame([
    {"종목코드": "000100", "시가총액": 1_000_000_000_000.0, "종가": 10000.0,
     "기준일": D[0]},
    {"종목코드": "000200", "시가총액": 10_000_000_000.0, "종가": 10000.0,
     "기준일": D[0]},
])
sh = perf.shares_outstanding(tk)
b = perf.index_benchmark(pxb, sh, start=D[0], end=D[-1], top_n=200)
check(0.18 < b["누적"].iloc[-1] - 1 < 0.21,
      f"시총가중이 지켜짐 (+{b['누적'].iloc[-1] - 1:.2%}, 동일가중이면 0% 근처)")
b1 = perf.index_benchmark(pxb, sh, start=D[0], end=D[-1], top_n=1)
check(abs(b1["누적"].iloc[-1] - b["누적"].iloc[-1]) < 0.01,
      "상위 1종목만 담아도 거의 같음 — 가중이 시총을 따름")

print("\n[회전율]")
val6 = pd.Series([10_000_000.0] * len(D), index=D)
tr6 = pd.DataFrame([
    {"기준일": D[2], "계좌": "main", "구분": "매수", "종목코드": "000100",
     "종목명": "가", "체결가": 10000.0, "체결수량": 250.0, "체결일": D[2]},
])
to = perf.turnover(tr6, val6, "main")
check(abs(float(to.iloc[0]) - 0.25) < 1e-9,
      f"체결 250만 ÷ 평가액 1,000만 = {float(to.iloc[0]):.0%}")

print("\n[규칙 준수]")
state = pd.DataFrame([
    {"종목코드": f"{i:06d}", "등분": i % 4, "기준금액": (0.0 if i >= 96 else 300_000.0)}
    for i in range(100)])
sec = {f"{i:06d}": ("IT" if i < 60 else "산업재") for i in range(100)}
rc = perf.rule_check(state, pd.DataFrame(), "main", sector_map=sec,
                     n_target=100, tranches=4)
check(rc["보유종목수"] == 96 and rc["미매수"] == 4,
      f"미매수(기준금액 0)를 보유로 세지 않음 (보유 {rc['보유종목수']})")
check(rc["종목수편차"] == 0, "목표 100종목과 편차 0")
check(abs(rc["최대섹터비중"] - 60 / 96) < 0.02,
      f"최대 섹터 비중 {rc['최대섹터비중']:.1%} — 금액 기준으로 계산")

print("\n[백테스트 대비 괴리]")
rng = np.random.default_rng(42)
bt = pd.Series(rng.normal(0.0005, 0.01, 2000))
mid = perf.backtest_percentile(
    float((1 + bt).cumprod().pct_change(5).dropna().median()), bt, 5)
check(mid and 0.05 <= mid["분위"] <= 0.95 and mid["판정"] == "정상 범위",
      f"중앙값 근처면 정상 범위 (분위 {mid.get('분위', 0):.0%})")
low = perf.backtest_percentile(-0.25, bt, 5)
check(low and low["분위"] < 0.05 and "확인" in low["판정"],
      f"크게 밑돌면 확인 필요 (분위 {low.get('분위', 0):.1%})")
check(perf.backtest_percentile(0.01, bt.iloc[:3], 5) == {},
      "표본이 모자라면 조용히 빈 결과 — 가짜 판정을 내지 않음")

print("\n[주가가 스냅샷보다 뒤처질 때]")
# 목요일 종가까지만 받고 금요일 저녁에 재동기화하면 흔히 생깁니다.
px_stale = px.loc[px.index <= D[5]]
log_late = pd.DataFrame([
    {"기준일": D[7], "계좌": "alt", "종목코드": "000100", "종목명": "가",
     "평가금액": 1_000_000, "수량": 100}])
v_late = perf.daily_value(perf.positions_timeline(log_late, "alt", px_stale),
                          px_stale)
check(len(v_late) >= 1,
      f"스냅샷이 주가보다 뒤여도 곡선이 비지 않음 ({len(v_late)}점)")

print("\n[첫 주 체결의 회전율]")
# 체결일이 평가액 곡선 시작보다 앞서면 ffill만으로는 분모가 NaN이 됩니다
v_first = pd.Series([10_000_000.0], index=[D[5]])
tr_first = pd.DataFrame([
    {"기준일": D[2], "계좌": "main", "구분": "매수", "종목코드": "000100",
     "종목명": "가", "체결가": 10000.0, "체결수량": 100.0, "체결일": D[2]}])
to_first = perf.turnover(tr_first, v_first, "main")
check(len(to_first) == 1 and abs(float(to_first.iloc[0]) - 0.10) < 1e-9,
      f"곡선보다 앞선 체결도 회전율이 나옴 ({float(to_first.iloc[0]):.0%})")

print("\n[데이터가 없을 때]")
e = pd.DataFrame()
check(perf.price_pivot(pd.DataFrame()).empty,
      "주가가 비어도 빈 표 — 화면에서 주가를 못 받아도 앱이 안 죽음")
check(perf.price_pivot(pd.DataFrame({"a": [1]})).empty, "칸 이름이 달라도 빈 표")
check(perf.positions_timeline(e, "main", px).empty, "보유기록 없으면 빈 표")
check(perf.daily_value(pd.DataFrame(), px).empty, "보유 없으면 빈 곡선")
check(perf.twr(pd.Series(dtype=float)).empty, "평가액 없으면 빈 수익률")
check(perf.net_flows(e, "main").empty, "원장 없으면 빈 현금흐름")
check(perf.position_pnl(e, e, px, "main").empty, "둘 다 없으면 빈 손익표")
check(perf.rule_check(pd.DataFrame(columns=["종목코드", "등분", "기준금액"]),
                      e, "main")["보유종목수"] == 0, "빈 상태도 처리")


print("\n[못 믿을 TWR을 숫자로 내보내지 않는가 — 실제 사고]")
# 2026-10-21: 분할 진입 중이던 배우자 계좌가 9일에 +93.57%로 찍혔습니다.
# 실제 손익은 -145,625원. 원인은 체결일이 '파일을 넣은 날'로 적혀 현금흐름이
# 측정 구간 밖으로 빠진 것 — 그러면 주식을 산 것이 통째로 수익이 됩니다.
_d = pd.bdate_range("2026-10-12", periods=9)
_v = pd.Series([2_000_000, 2_010_000, 2_600_000, 2_610_000, 3_200_000,
                3_190_000, 3_800_000, 3_810_000, 3_860_000],
               index=_d, dtype=float)
_t_bad = perf.twr(_v, None)                      # 현금흐름 누락
_r_bad = float(_t_bad["누적"].iloc[-1] - 1)
check(_r_bad > 0.5,
      f"현금흐름이 없으면 TWR이 터집니다 ({_r_bad:+.1%}) — 재현")
_tr = perf.twr_trust(_t_bad)
check(not _tr["신뢰"], f"그걸 못 믿는다고 판정 ({_tr['점프일수']}일 점프)")
check("체결" in _tr["사유"] or "입출금" in _tr["사유"],
      "무엇을 고쳐야 하는지 사유에 적힘")

_f = pd.Series(0.0, index=_d)
_f.iloc[2] = _f.iloc[4] = _f.iloc[6] = 600_000
_t_ok = perf.twr(_v, _f)                         # 제 날짜에 들어온 경우
_r_ok = float(_t_ok["누적"].iloc[-1] - 1)
check(abs(_r_ok) < 0.05,
      f"현금흐름이 제 날짜에 있으면 실제 수익률 ({_r_ok:+.2%})")
check(perf.twr_trust(_t_ok)["신뢰"], "그건 믿어도 된다고 판정")

# 주가만으로 하루 8%는 못 움직인다는 가정이 100종목에서 타당한지 —
# 평범한 등락은 경고가 뜨면 안 됩니다 (안 그러면 경고가 무의미해집니다)
_calm = pd.Series([1_000_000 * (1.004 ** i) for i in range(20)],
                  index=pd.bdate_range("2026-09-01", periods=20), dtype=float)
check(perf.twr_trust(perf.twr(_calm, None))["신뢰"],
      "하루 0.4%씩 꾸준히 오르는 정상 곡선은 경고 없음")


print("\n[평가액 곡선과 현금흐름의 시계 맞추기 — 2026-10-22 실측]")
# 금요일 10/16 체결 → 일요일 10/18 재동기화 → 월요일 10/19에 평가액 점프.
# 체결일은 10/16으로 **맞는데도** 하루가 어긋나 점프가 수익으로 잡혔습니다.
_dy = pd.bdate_range("2026-10-12", "2026-10-22")
_vv = pd.Series(30_000_000.0, index=_dy)
_vv.loc["2026-10-19":] = 36_231_798.0
_fl = pd.Series({pd.Timestamp("2026-10-16"): 6_200_000.0})
_sn = pd.DatetimeIndex(["2026-10-12", "2026-10-18"])

_t0 = perf.twr(_vv, _fl)
check(not perf.twr_trust(_t0)["신뢰"],
      f"옮기기 전에는 못 믿는다고 판정 ({(_t0['누적'].iloc[-1]-1):+.2%})")
_al = perf.align_flows(_fl, _vv.index, _sn)
check(list(_al.index) == [pd.Timestamp("2026-10-19")],
      f"현금흐름이 10/19로 옮겨짐 ({[f'{d:%m/%d}' for d in _al.index]})")
check(abs(float(_al.iloc[0]) - 6_200_000) < 1, "금액은 그대로")
_t1 = perf.twr(_vv, _al)
check(perf.twr_trust(_t1)["신뢰"],
      f"옮긴 뒤에는 믿을 수 있음 ({(_t1['누적'].iloc[-1]-1):+.2%})")
check(abs(float(_t1["누적"].iloc[-1] - 1)) < 0.02,
      f"수익률이 현실적인 범위 ({(_t1['누적'].iloc[-1]-1):+.2%})")

print("\n[아직 스냅샷에 안 잡힌 거래는 현금흐름에서 뺀다]")
# 마지막 스냅샷 뒤에 산 종목은 평가액 곡선이 아직 모릅니다(옛 수량으로
# 계산 중). 현금흐름만 넣으면 없는 손실이 생깁니다.
_late = pd.Series({pd.Timestamp("2026-10-21"): 5_000_000.0})
_al2 = perf.align_flows(_late, _vv.index, _sn)
check(len(_al2) == 0, f"스냅샷 뒤 거래는 버림 ({len(_al2)}건)")

print("\n[옮길 것이 없으면 그대로]")
_fl3 = pd.Series({pd.Timestamp("2026-10-13"): 1_000_000.0})
_al3 = perf.align_flows(_fl3, _vv.index, pd.DatetimeIndex(["2026-10-13"]))
check(list(_al3.index) == [pd.Timestamp("2026-10-13")],
      "스냅샷과 체결일이 같은 거래일이면 제자리")
check(len(perf.align_flows(pd.Series(dtype=float), _vv.index, _sn)) == 0,
      "빈 현금흐름도 처리")
check(len(perf.align_flows(_fl, _vv.index, pd.DatetimeIndex([]))) == 0,
      "스냅샷이 없으면 빈 결과")

# ── 퀀트로 산 종목만 (2026-11-28) ─────────────────────────────
# 상수 국장이 -7.57%로 나왔는데 증권사 앱은 -2.76%. 10월에 원래 들고 있던
# 80종목을 정리하는 동안 지수가 주마다 -10%씩 빠졌고, 그 손실이 전부
# 퀀트 성과로 잡혀 있었습니다. 원래 종목(원장에 '매수'가 없는 종목)은
# 등락도 매매도 빼고, 손으로 셀 수 있는 숫자로 확인합니다.
print("\n[퀀트로 산 종목만 — 원래 들고 있던 종목은 빼는가]")
_D = pd.bdate_range("2026-10-12", "2026-10-20")
_P = {"L": [10000, 9500, 9000, 8500, 8000, 8000, 8000],     # 원래 종목: -20%
      "Q": [10000, 10000, 10000, 10000, 11000, 11000, 12100],
      "R": [10000] * 7, "S": [20000] * 7}
_pxq = pd.DataFrame(_P, index=_D)
_T = lambda d: pd.Timestamp(d)                                   # noqa: E731
_trq = pd.DataFrame([
    {"기준일": _T("2026-10-14"), "계좌": "main", "구분": "매도", "종목코드": "L",
     "체결가": 9000.0, "체결수량": 100.0, "체결일": _T("2026-10-14")},
    {"기준일": _T("2026-10-14"), "계좌": "main", "구분": "매수", "종목코드": "Q",
     "체결가": 10000.0, "체결수량": 10.0, "체결일": _T("2026-10-14")},
    {"기준일": _T("2026-10-19"), "계좌": "main", "구분": "비중확대", "종목코드": "Q",
     "체결가": 11000.0, "체결수량": 10.0, "체결일": _T("2026-10-19")},
    # 체결단가 오타 (10,000 → 100,000)
    {"기준일": _T("2026-10-19"), "계좌": "main", "구분": "매수", "종목코드": "R",
     "체결가": 100000.0, "체결수량": 5.0, "체결일": _T("2026-10-19")},
    # 체결내역을 안 올린 매수
    {"기준일": _T("2026-10-19"), "계좌": "main", "구분": "매수", "종목코드": "S",
     "체결가": np.nan, "체결수량": np.nan, "체결일": pd.NaT},
])
_posq = pd.DataFrame({"L": [100.0, 0.0, 0.0], "Q": [0.0, 10.0, 20.0],
                      "R": [0.0, 0.0, 5.0], "S": [0.0, 0.0, 3.0]},
                     index=pd.DatetimeIndex(["2026-10-12", "2026-10-16", "2026-10-19"]))
_ent = perf.entry_dates(_trq, "main")
check(set(_ent) == {"Q", "R", "S"} and _ent["Q"] == _T("2026-10-14"),
      f"퀀트 종목 = 원장에 '매수'가 있는 종목 ({sorted(_ent)})")
_fq = perf.sleeve_flows(perf.sleeve_positions(_posq, _ent), _trq, "main",
                        _pxq, _D)
check(abs(_fq.get(_T("2026-10-19"), 0) - 220_000) < 1,
      f"10/19 현금흐름 = 체결 110,000 + 오타는 종가 50,000 + 체결 없는 매수는 "
      f"종가 60,000 = 220,000 ({_fq.get(_T('2026-10-19'), 0):,.0f})")
_twq = perf.sleeve_twr(_posq, _trq, "main", _pxq)
check(_twq.index[0] == _T("2026-10-16"),
      f"첫 퀀트 종목이 들어온 날부터 잼 ({_twq.index[0]:%m/%d})")
check(abs(float(_twq["누적"].iloc[-1]) - 352 / 330) < 1e-9,
      f"퀀트 종목만 수익률 = 352/330-1 = +6.67% "
      f"({float(_twq['누적'].iloc[-1]) - 1:+.2%})")
check(perf.twr_trust(_twq)["신뢰"], "오타·체결 누락이 있어도 설명 안 되는 점프 없음")
check(len(perf.sleeve_twr(_posq, _trq.iloc[:1], "main", _pxq)) == 0,
      "퀀트 종목이 하나도 없으면 빈 결과 (원래 종목만 팔았음)")

# 종목이 적은 바구니는 하루 8%를 넘게 움직이는 게 정상입니다. 처음 몇 주
# 몇 종목짜리였던 상수 국장이 이것 때문에 '체결내역 필요'로 숨겨졌습니다.
print("\n[적은 종목 바구니 — 정상 등락을 점프로 오판하지 않는가]")
_d4 = pd.bdate_range("2026-10-12", periods=4)
_t4 = pd.DataFrame({"평가액": [1_000_000.0, 1_150_000.0, 1_150_000.0, 1_725_000.0],
                    "순입출금": [0.0] * 4, "종목수": [4, 4, 4, 4]}, index=_d4)
_tr4 = perf.twr_trust(_t4)
check(_tr4["점프일수"] == 1 and _t4.index[3] in _tr4["날짜"],
      f"4종목 바구니: 하루 +15%는 정상, +50%는 점프 ({_tr4['점프일수']}일)")
check(not perf.twr_trust(_t4.drop(columns="종목수"))["신뢰"]
      and perf.twr_trust(_t4.drop(columns="종목수"))["점프일수"] == 2,
      "종목수를 모르면 예전처럼 8% 하나로 판정")
check("종목수" in _twq.columns and int(_twq["종목수"].iloc[-1]) == 3,
      f"퀀트 곡선에 그날 종목 수가 붙음 ({int(_twq['종목수'].iloc[-1])})")

# ── 돈으로 — 매매 수익(퀀트)과 계좌 수익(기존 포함) (2026-12-08) ────
# 수익률만 있고 '얼마 벌었나'가 없었습니다. 원장 체결가로 세고, 원래 들고
# 있던 종목은 첫 보유목록 평가액을 원가로 봅니다. 손으로 셀 수 있는 숫자로:
#   L 원래 100주(시작 10,000) → 10/14에 9,000에 정리       기존 실현 −100,000
#   A 10/12 퀀트 매수 10주 @9,900, 10/16 5주 @11,000 매도  퀀트 실현 +5,500
#     남은 5주 × (12,000 − 9,900)                           퀀트 평가 +10,500
#   M 원래 10주(시작 50,000) → 10/19 퀀트가 새로 '매수' 주문, 10/20 10주
#     @52,000 체결. 10/19 종가 55,000에 넘겨받음            기존 평가 +50,000
#     20주 × 54,000 − (550,000 + 520,000)                   퀀트 평가 +10,000
#   B 10/20 3주, 체결단가 오타 200,000 (종가 20,000) → 종가로  퀀트 평가 +3,000
#   X 원장 매수도 첫 보유목록에도 없는 매도 → 원가미상, 손익에서 뺌
print("\n[돈으로 — 매매 수익과 계좌 수익을 손으로 센 값과 맞추는가]")
_Dm = pd.bdate_range("2026-10-12", "2026-10-23")
_pxm = pd.DataFrame({
    "A": [10000] * 4 + [11000] * 5 + [12000],
    "L": [10000, 9500, 9000] + [8500] * 7,
    "M": [50000] * 5 + [55000, 52000, 53000, 53500, 54000],
    "B": [20000] * 9 + [21000],
    "X": [5000] * 10}, index=_Dm).astype(float)
_hlm = pd.DataFrame([
    {"기준일": _T("2026-10-12"), "계좌": "main", "종목코드": "L", "종목명": "엘",
     "평가금액": 1_000_000.0, "수량": 100.0},
    {"기준일": _T("2026-10-12"), "계좌": "main", "종목코드": "M", "종목명": "엠",
     "평가금액": 500_000.0, "수량": 10.0},
    {"기준일": _T("2026-10-12"), "계좌": "main", "종목코드": "A", "종목명": "에이",
     "평가금액": 100_000.0, "수량": 10.0},
    {"기준일": _T("2026-10-19"), "계좌": "main", "종목코드": "A", "종목명": "에이",
     "평가금액": 55_000.0, "수량": 5.0}])


def _fl(d0, kind, code, p, q, d1):
    return {"기준일": _T(d0), "계좌": "main", "구분": kind, "종목코드": code,
            "종목명": "", "체결가": p, "체결수량": q, "체결일": _T(d1)}


_trm = pd.DataFrame([
    _fl("2026-10-08", "매수", "A", 9900.0, 10.0, "2026-10-12"),
    _fl("2026-10-14", "매도", "L", 9000.0, 100.0, "2026-10-14"),
    _fl("2026-10-16", "매도", "A", 11000.0, 5.0, "2026-10-16"),
    _fl("2026-10-19", "매수", "M", 52000.0, 10.0, "2026-10-20"),
    _fl("2026-10-19", "매수", "B", 200000.0, 3.0, "2026-10-20"),
    _fl("2026-10-21", "매도", "X", 5000.0, 4.0, "2026-10-21"),
    # 체결 안 된 주문은 손익에 들어가면 안 됩니다
    _fl("2026-10-19", "매수", "A", np.nan, np.nan, "2026-10-20"),
])
_m = perf.account_pnl(_trm, _hlm, "main", _pxm)
_q, _o, _a = _m["퀀트"], _m["기존"], _m["계좌"]
check(abs(_q["실현"] - 5_500) < 1e-6 and abs(_q["평가"] - 23_500) < 1e-6,
      f"매매 수익: 실현 +5,500 · 평가 +23,500 ({_q['실현']:+,.0f} · {_q['평가']:+,.0f})")
check(abs(_q["손익"] - 29_000) < 1e-6, f"매매 수익 합 +29,000 ({_q['손익']:+,.0f})")
check(abs(_o["실현"] + 100_000) < 1e-6 and abs(_o["평가"] - 50_000) < 1e-6,
      f"기존 종목: 정리 −100,000 · 퀀트에 넘기기 전 +50,000 "
      f"({_o['실현']:+,.0f} · {_o['평가']:+,.0f})")
check(abs(_a["손익"] - (_q["손익"] + _o["손익"])) < 1e-6 and abs(_a["손익"] + 21_000) < 1e-6,
      f"계좌 수익 = 매매 + 기존 = −21,000 ({_a['손익']:+,.0f})")
check(_m["오타보정"] == 1, f"체결단가 오타는 그날 종가로 ({_m['오타보정']}건)")
check(_m["원가미상_매도종목"] == 1 and abs(_m["원가미상_매도금액"] - 20_000) < 1e-6,
      f"원가를 모르는 매도는 빼고 따로 셈 ({_m['원가미상_매도종목']}종목 "
      f"{_m['원가미상_매도금액']:,.0f})")
check(_m["원가미상"]["기존"] == [1, 20_000.0] and _m["원가미상"]["퀀트"] == [0, 0.0],
      f"원가 모르는 매도를 구분별로 셈 — 퀀트 전 종목 X는 기존 몫 "
      f"(기존 {_m['원가미상']['기존']} · 퀀트 {_m['원가미상']['퀀트']})")
_by = _m["종목별"]
_mm = _by[_by["종목코드"] == "M"].set_index("구분")
check(set(_mm.index) == {"기존", "퀀트"} and _mm.loc["기존", "상태"] == "넘김",
      "원래 종목을 퀀트가 새로 사면 두 줄 — 기존(넘김)과 퀀트")
check(abs(_by.groupby("구분")["손익"].sum().get("퀀트", 0) - _q["손익"]) < 1e-6
      and abs(_by["손익"].sum() - _a["손익"]) < 1e-6,
      "종목별 표를 더하면 맨 위 두 숫자가 됨")
check(_m["시작일"] == _T("2026-10-12"), "시작일 = 첫 보유목록 날")
# 원래 종목이 없는 계좌(은진)는 두 숫자가 같아야 합니다
_m2 = perf.account_pnl(_trm[_trm["종목코드"].isin(["A", "B"])],
                       _hlm[_hlm["종목코드"] == "A"], "main", _pxm)
check(_m2["기존"]["종목수"] == 0 and abs(_m2["계좌"]["손익"] - _m2["퀀트"]["손익"]) < 1e-9,
      f"원래 종목이 없으면 계좌 수익 = 매매 수익 ({_m2['계좌']['손익']:+,.0f})")
_m3 = perf.account_pnl(_trm, pd.DataFrame(), "main", _pxm)
check(_m3["시작일"] is None and _m3["기존"]["종목수"] == 0,
      "보유목록이 없으면 원장 매수 종목만으로 셈 (기존 없음)")

# ── 체결단가 오타가 '아픈 손가락'으로 새지 않는가 (2026-12-10) ─────
# 혜인 11주를 7,4xx원에 샀는데 74,000원으로 올라가 평단 23,554원,
# '아픈 손가락' -73.3%로 떴습니다. 수익률·매매 수익은 이미 그날 종가로
# 막고 있었는데 보유 종목 평단(position_pnl)만 날것을 썼습니다.
print("\n[체결단가 오타 — 평단·아픈 손가락이 그날 종가로 막히고, 목록에 뜨는가]")
_hlB = pd.concat([_hlm, pd.DataFrame([
    {"기준일": _T("2026-10-21"), "계좌": "main", "종목코드": c, "종목명": c,
     "평가금액": v, "수량": q} for c, v, q in (("A", 55_000.0, 5.0),
                                              ("M", 1_060_000.0, 20.0),
                                              ("B", 60_000.0, 3.0))])],
                 ignore_index=True)
_pp = perf.position_pnl(_trm, _hlB, _pxm, "main")
_bB = _pp[_pp["종목코드"] == "B"].iloc[0]
check(abs(_bB["평단"] - 20_000) < 1e-6 and abs(_bB["수익률"] - 0.05) < 1e-9,
      f"오타 200,000원 대신 그날 종가 20,000원이 평단 ({_bB['평단']:,.0f}, "
      f"{_bB['수익률']:+.1%})")
_sf = perf.suspect_fills(_trm, "main", _pxm)
check(len(_sf) == 1 and _sf.iloc[0]["종목코드"] == "B"
      and abs(_sf.iloc[0]["배율"] - 10) < 1e-9,
      f"오타 의심 목록에 그 한 건만 ({len(_sf)}건, {_sf['종목코드'].tolist()})")
check(len(perf.suspect_fills(_trm[_trm["종목코드"] != "B"], "main", _pxm)) == 0,
      "멀쩡한 체결은 목록에 안 뜸")

# ── 상호 변경 — 화면은 가장 최근 이름을 쓰는가 (2026-12-20) ─────────
# 동국제약 → DK센텔리안: 증권사 보유목록이 12/11까지 옛 이름, 12/18부터 새 이름.
# 예전에는 처음 본 이름을 끝까지 써서 옛 이름이 남았습니다.
print("\n[상호 변경 — 가장 최근 이름을 쓰는가]")
_hn = pd.DataFrame([
    {"기준일": _T("2026-12-11"), "계좌": "main", "종목코드": "86450",
     "종목명": "동국제약", "평가금액": 341_250.0, "수량": 13.0},
    {"기준일": _T("2026-12-18"), "계좌": "main", "종목코드": "086450",
     "종목명": "DK센텔리안", "평가금액": 347_100.0, "수량": 13.0}])
_tn = pd.DataFrame([{"기준일": _T("2026-11-13"), "계좌": "main", "구분": "매수",
                     "종목코드": "086450", "종목명": "동국제약", "체결가": 25_000.0,
                     "체결수량": 13.0, "체결일": _T("2026-11-14")}])
_nm = perf.latest_names("main", _hn, _tn)
check(_nm.get("086450") == "DK센텔리안",
      f"보유목록·원장 중 가장 최근 이름 ({_nm.get('086450')})")
_pxn = pd.DataFrame({"086450": [26_000.0, 26_700.0]},
                    index=pd.to_datetime(["2026-12-17", "2026-12-18"]))
_pn = perf.position_pnl(_tn, _hn, _pxn, "main")
check(len(_pn) == 1 and _pn.iloc[0]["종목명"] == "DK센텔리안",
      f"보유 종목 손익 표도 새 이름 ({_pn['종목명'].tolist()})")
_an = perf.account_pnl(_tn, _hn, "main", _pxn)["종목별"]
check(set(_an["종목명"]) == {"DK센텔리안"},
      f"매매 손익 표도 새 이름 ({sorted(set(_an['종목명']))})")
import kor_ticker  # noqa: E402
_fx = kor_ticker.apply_name_fix(pd.Series(["086450", "005930"]),
                                pd.Series(["동국제약", "삼성전자"]))
check(_fx.tolist() == ["DK센텔리안", "삼성전자"],
      f"KRX가 아직 옛 이름이면 config의 새 이름을 씀 ({_fx.tolist()})")

print()
if FAIL:
    print(f"실패 {FAIL}건 — 고치기 전에는 수익률 숫자를 믿지 마세요.")
    sys.exit(1)
print("전체 통과 — 입금이 수익으로 섞이지 않고, 모르는 값은 비워 둡니다.")

# 점검은 여기서 끝났습니다. 아래는 종료 처리입니다.
#
# DuckDB가 **인터프리터 종료 중에** SIGABRT를 내는 일이 있습니다 (2026-11-01
# Actions 러너 실측: 모든 점검이 통과하고 "전체 통과"까지 찍힌 뒤
# "terminate called without an active exception" · exit 134). 커넥션은
# 제대로 닫고 있고(read_sql이 finally로 close), 터지는 건 네이티브 스레드
# 정리 단계입니다. 워크플로우는 그 134를 '점검 실패'로 읽어 주문서를
# 막습니다 — 멀쩡한 코드로 거래를 못 하게 되는 쪽이 훨씬 나쁩니다.
#
# 그래서 결과를 확정한 뒤 os._exit로 바로 끝냅니다. 종료 코드는 점검
# 결과만 반영합니다(0=통과, 1=실패).
sys.stdout.flush()
sys.stderr.flush()
os._exit(1 if FAIL else 0)
