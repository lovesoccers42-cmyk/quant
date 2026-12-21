# -*- coding: utf-8 -*-
"""실제 운용 성과 — 원장·보유기록·주가로 수익률과 규칙 준수를 계산합니다.

백테스트는 '이 규칙이 과거에 통했나'를 말합니다. 이 모듈은 '지금 내 계좌가
그 규칙대로 가고 있나'를 말합니다. 둘은 다른 질문이고, 벌어지는 지점이
전략이 망가지는 지점입니다.

설계에서 중요한 세 가지
--------------------------------------------------------------------
1. **시간가중수익률(TWR)로 잽니다.** 분할 진입 중에는 매주 돈을 더 넣습니다.
   평가액의 증가분을 그대로 수익이라고 하면 '입금'이 '수익'으로 잡힙니다
   (배우자 계좌: 4주에 걸쳐 1,000만원을 넣는 동안 평가액은 210만 → 1,000만
   으로 늘지만 수익률은 0에 가깝습니다). 그래서 매일 평가액 변화에서 그날의
   순입출금을 빼고 곱해 나갑니다 — 입금 일정과 무관한 '모델의 실력'이 남습니다.

2. **수량은 보유기록 스냅샷의 계단함수입니다.** 매주 재동기화가 그 날의
   보유 수량을 남기므로, 두 스냅샷 사이에는 앞 스냅샷의 수량을 그대로 씁니다.
   주마다 점이 하나씩 늘어 저절로 촘촘해집니다. 수량 칸이 비어 있던 주는
   평가금액 ÷ 그날 종가로 역산합니다.

3. **벤치마크는 백테스트와 같은 정의**입니다 — 시총 상위 200종목 시총가중
   (지수 근사). 정의가 다르면 '백테스트 대비 괴리'가 벤치마크 차이인지
   전략 차이인지 구분할 수 없습니다.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

INDEX_N = 200          # backtest.INDEX_N과 같아야 합니다 (아래 테스트가 확인)
BUY_WORDS = ("매수", "현금투입", "비중확대")
SELL_WORDS = ("매도", "비중축소")


# ── 준비 ────────────────────────────────────────────────────────────
def _c6(x) -> str:
    """스칼라 하나 — 숫자로만 된 코드에만 앞자리 0을 채웁니다."""
    t = str(x).strip()
    return t.zfill(6) if t.isdigit() else t


def _code6(s) -> pd.Series:
    """종목코드 정규화 — **숫자로만 된 코드에만** 앞자리 0을 채웁니다.

    왜 조건을 붙였나: 예전에는 무조건 `zfill(6)`이었습니다. 한국 종목코드는
    전부 숫자라 문제가 없었지만, 대시보드가 미국 계좌까지 그리게 되면서
    같은 함수에 티커가 들어옵니다. `'AAPL'.zfill(6)`은 `'00AAPL'`이고
    `'KO'`는 `'0000KO'`입니다 — 주가와 종목코드가 안 맞아 평가액 곡선과
    종목별 손익이 **조용히 비어 버립니다**. store._normalize에서 똑같은
    사고를 이미 한 번 냈습니다(2026-10-21, 미국 상태에 '0000KO'가 저장).
    """
    v = pd.Series(s).astype(str).str.strip()
    digits = v.str.fullmatch(r"\d+").fillna(False)
    return v.where(~digits, v.str.zfill(6))


def price_pivot(price: pd.DataFrame, codes=None, *,
                date_col: str = "날짜", code_col: str = "종목코드",
                close_col: str = "종가") -> pd.DataFrame:
    """날짜 × 종목코드 종가 표. codes를 주면 그 종목만.

    빈 입력도 빈 표로 돌려줍니다 — 화면에서 주가를 못 받았을 때 여기서
    터지면 앱 전체가 멈춥니다(탭 하나만 비는 게 맞습니다).
    """
    if price is None or len(price) == 0 or not {
            date_col, code_col, close_col} <= set(price.columns):
        return pd.DataFrame()
    df = price[[date_col, code_col, close_col]].copy()
    df[code_col] = _code6(df[code_col])
    if codes is not None:
        want = {_c6(c) for c in codes}
        df = df[df[code_col].isin(want)]
    df[date_col] = pd.to_datetime(df[date_col])
    out = (df.pivot_table(index=date_col, columns=code_col,
                          values=close_col, aggfunc="last")
           .sort_index())
    return out


def shares_outstanding(ticker: pd.DataFrame, *, code_col: str = "종목코드",
                       mcap_col: str = "시가총액", close_col: str = "종가",
                       asof_col: str = "기준일") -> pd.Series:
    """시가총액 ÷ 종가 = 주식수(근사). 지수 벤치마크 가중에 씁니다.

    backtest._shares와 같은 근사입니다. 종목표의 마지막 기준일만 씁니다 —
    과거 주식수를 쓰면 증자·감자가 지수에 가짜 수익으로 들어옵니다.
    """
    if ticker.empty:
        return pd.Series(dtype="float64")
    t = ticker
    if asof_col in t.columns:
        t = t[t[asof_col] == t[asof_col].max()]
    code = _code6(t[code_col])
    mcap = pd.to_numeric(t[mcap_col], errors="coerce")
    close = pd.to_numeric(t[close_col], errors="coerce")
    sh = (mcap / close).replace([np.inf, -np.inf], np.nan)
    sh.index = code
    sh = sh[sh > 0]
    return sh.groupby(level=0).last()


# ── 보유 수량의 시간선 ──────────────────────────────────────────────
def positions_timeline(holdings_log: pd.DataFrame, account: str,
                       px: pd.DataFrame) -> pd.DataFrame:
    """재동기화 스냅샷 → 날짜 × 종목코드 보유수량 표 (스냅샷 날짜만).

    수량이 비어 있으면 평가금액 ÷ 그날 종가로 역산합니다. 그날 종가가 없으면
    (휴장일 기준으로 적었거나 거래정지) 직전 종가를 씁니다.
    """
    if holdings_log.empty:
        return pd.DataFrame()
    h = holdings_log[holdings_log["계좌"].astype(str) == str(account)].copy()
    if h.empty:
        return pd.DataFrame()
    h["기준일"] = pd.to_datetime(h["기준일"])
    h["종목코드"] = _code6(h["종목코드"])
    h["수량"] = pd.to_numeric(h.get("수량"), errors="coerce")
    h["평가금액"] = pd.to_numeric(h["평가금액"], errors="coerce")

    ff = px.ffill() if len(px) else px
    rows = []
    for asof, g in h.groupby("기준일"):
        close = None
        if len(ff):
            upto = ff.loc[:asof]
            if len(upto):
                close = upto.iloc[-1]
        for _, r in g.iterrows():
            qty = r["수량"]
            if not np.isfinite(qty) or qty <= 0:
                p = close.get(r["종목코드"]) if close is not None else None
                qty = (r["평가금액"] / p) if (p and p > 0
                                           and np.isfinite(r["평가금액"])) else np.nan
            rows.append({"기준일": asof, "종목코드": r["종목코드"], "수량": qty})
    out = (pd.DataFrame(rows)
           .pivot_table(index="기준일", columns="종목코드", values="수량",
                        aggfunc="last")
           .sort_index())
    # **스냅샷에 없는 종목은 0주입니다.** 재동기화는 그 날 보유의 전체를
    # 적으므로, 어떤 종목이 그 스냅샷에 없다는 것은 '모른다'가 아니라
    # '팔아서 없다'는 뜻입니다.
    #
    # 왜 이 한 줄이 중요한가 (2026-11-11 실측): 비워 두면 daily_value의
    # ffill이 **직전 스냅샷의 수량을 그대로 끌고 옵니다.** 그러면 팔아서
    # 없어진 종목이 평가액에 계속 남습니다. 미국 main이 10/31 58종목에서
    # 11/04 54종목으로 바뀔 때 팔린 30종목($10,667)이 11/04 평가액에
    # 그대로 남아, 실제 $12,165인 계좌가 $22,832로 계산됐고 7일 수익률이
    # **+53%** 로 찍혔습니다(실제는 -0.8%). 한국도 같은 코드라 매주 팔린
    # 종목이 조금씩 쌓여 수익률을 부풀리고 있었습니다.
    return out.fillna(0.0)


def daily_value(positions: pd.DataFrame, px: pd.DataFrame,
                end=None) -> pd.Series:
    """일별 보유 평가액. 스냅샷 사이는 앞 스냅샷의 수량을 유지합니다."""
    if positions.empty or px.empty:
        return pd.Series(dtype="float64")
    # 주가가 스냅샷 날짜보다 하루 이틀 뒤처지는 일이 흔합니다(목요일 종가로
    # 받고 금요일 저녁에 재동기화). 그때 start를 스냅샷 날짜로 두면 거래일이
    # 하나도 안 잡혀 곡선이 조용히 비어 버립니다 — 마지막 거래일로 당깁니다.
    start = positions.index.min()
    if len(px) and start > px.index.max():
        start = px.index.max()
    end = pd.Timestamp(end) if end is not None else px.index.max()
    days = px.loc[(px.index >= start) & (px.index <= end)].index
    if not len(days):
        return pd.Series(dtype="float64")
    # 스냅샷을 거래일에 맞춰 계단식으로 펼칩니다 (reindex+ffill).
    qty = positions.reindex(positions.index.union(days)).ffill().reindex(days)
    close = px.reindex(index=days).ffill()
    cols = [c for c in qty.columns if c in close.columns]
    if not cols:
        return pd.Series(dtype="float64")
    v = (qty[cols].fillna(0.0) * close[cols]).sum(axis=1, min_count=1)
    return v.dropna()


# ── 현금흐름과 시간가중수익률 ───────────────────────────────────────
def net_flows(trades: pd.DataFrame, account: str) -> pd.Series:
    """체결일별 순매수금액(+ 매수, - 매도). 체결된 건만 셉니다.

    체결가가 없는 행은 **일어나지 않은 거래**이거나 아직 체결내역을 안 넣은
    것입니다. 어느 쪽이든 현금흐름이 아니므로 제외합니다 — 계획가로 넣으면
    수익률에 없는 거래가 섞입니다.
    """
    if trades.empty:
        return pd.Series(dtype="float64")
    t = trades[trades["계좌"].astype(str) == str(account)].copy()
    px = pd.to_numeric(t.get("체결가"), errors="coerce")
    qty = pd.to_numeric(t.get("체결수량"), errors="coerce")
    ok = px.notna() & qty.notna() & (qty > 0)
    t, px, qty = t[ok], px[ok], qty[ok]
    if t.empty:
        return pd.Series(dtype="float64")
    kind = t["구분"].astype(str)
    sign = np.where(kind.str.contains("|".join(SELL_WORDS), na=False), -1.0, 1.0)
    when = pd.to_datetime(t["체결일"]).dt.normalize()
    flow = pd.Series(sign * px.to_numpy() * qty.to_numpy(), index=when.to_numpy())
    return flow.groupby(level=0).sum().sort_index()


def twr(value: pd.Series, flows: pd.Series | None = None) -> pd.DataFrame:
    """시간가중수익률. 입출금을 걷어내고 하루씩 곱해 나갑니다.

        r_t = (V_t - F_t) / V_(t-1) - 1

    F_t를 분모가 아니라 분자에서 빼는 이유: 입금이 장중 어느 시점에 들어왔는지
    모르므로 '그날 종가에 들어왔다'고 보는 쪽이 보수적입니다(수익률을 부풀리지
    않습니다).
    """
    v = value.dropna().sort_index()
    if len(v) < 1:
        return pd.DataFrame(columns=["평가액", "순입출금", "일수익률", "누적"])
    f = (flows if flows is not None else pd.Series(dtype="float64")).copy()
    f = f.reindex(v.index).fillna(0.0)
    prev = v.shift(1)
    r = (v - f) / prev - 1.0
    r.iloc[0] = 0.0
    r = r.replace([np.inf, -np.inf], np.nan).fillna(0.0)
    return pd.DataFrame({"평가액": v, "순입출금": f, "일수익률": r,
                         "누적": (1 + r).cumprod()})


def align_flows(flows: pd.Series, value_index, snapshots) -> pd.Series:
    """현금흐름을 **평가액 곡선이 그 거래를 알게 되는 날**로 옮깁니다.

    왜 필요한가 (2026-10-22 실측): 금요일 10/16에 체결하고 일요일 10/18에
    재동기화를 돌렸습니다. 평가액 곡선은 스냅샷에서만 보유 수량이 바뀌는
    계단이라, 새로 산 종목이 처음 나타나는 날은 10/18 다음 거래일인
    **10/19(월)** 입니다. 그런데 현금흐름은 실제 체결일인 10/16에 찍힙니다.
    하루가 어긋나서, 10/19의 평가액 점프 6,231,798원이 입출금으로 설명되지
    않고 **수익으로** 계산됐습니다.

    체결일을 틀리게 적는 것(그건 따로 고쳤습니다)과는 다른 문제입니다.
    둘 다 맞는데 **측정 시점이 다른** 것이고, 둘을 같은 시계에 올려야
    서로 상쇄됩니다.

    규칙: 체결일 f 이후(같은 날 포함) 첫 스냅샷 s를 찾고, s 이후 첫
    거래일에 그 현금흐름을 놓습니다. f 뒤에 스냅샷이 없으면 **버립니다** —
    평가액 곡선이 아직 그 거래를 모르므로(옛 수량으로 계산 중), 현금흐름만
    넣으면 없는 손실이 생깁니다.
    """
    out = pd.Series(dtype="float64")
    if flows is None or not len(flows):
        return out
    idx = pd.DatetimeIndex(value_index).sort_values()
    snap = pd.DatetimeIndex(pd.Index(snapshots)).sort_values()
    if not len(idx) or not len(snap):
        return out
    acc: dict = {}
    for f, amt in flows.items():
        f = pd.Timestamp(f).normalize()
        j = snap.searchsorted(f, side="left")       # f 이후 첫 스냅샷
        if j >= len(snap):
            continue                                # 아직 반영 안 된 거래
        k = idx.searchsorted(snap[j], side="left")  # 그 뒤 첫 거래일
        if k >= len(idx):
            continue
        d = idx[k]
        acc[d] = acc.get(d, 0.0) + float(amt)
    if not acc:
        return out
    return pd.Series(acc).sort_index()


# ── 퀀트로 산 종목만 ─────────────────────────────────────────────
# 대시보드의 수익률은 '퀀트가 산 종목'의 성과입니다. 시스템을 쓰기 전부터
# 들고 있던 종목(원장에 '매수'가 없는 종목)은 들고 있는 동안의 등락도,
# 팔 때의 손익도 넣지 않습니다.
#
# 왜 (2026-11-28 실측): 상수 국장이 -7.57%로 나왔는데 증권사 앱은 -2.76%
# 였습니다. 10월에 원래 들고 있던 80종목(2,228만원)을 정리하는 동안 지수가
# 주마다 -11%, -10%씩 빠졌고, 그 손실이 전부 퀀트 성과로 잡혀 있었습니다.
ENTRY_WORDS = ("매수",)            # 신규 편입만 — 비중확대·현금투입은 아님
FILL_PRICE_GAP = 0.5               # 체결가가 그날 종가와 이만큼 넘게 다르면 오타로 봅니다


def entry_dates(trades: pd.DataFrame, account: str) -> dict:
    """종목 → 퀀트가 처음 산 주문 날짜. 원장에 '매수'가 없는 종목은 없음.

    체결 기록이 없는 매수도 셉니다 — 체결내역을 안 올린 주가 있어도 그
    종목이 퀀트 종목이라는 사실은 같습니다. 실제로 안 샀다면 보유목록에
    없으니 평가액에 들어오지 않습니다.
    """
    if trades is None or trades.empty:
        return {}
    t = trades[trades["계좌"].astype(str) == str(account)]
    t = t[t["구분"].astype(str).str.strip().isin(ENTRY_WORDS)]
    if t.empty:
        return {}
    when = pd.to_datetime(t["기준일"], errors="coerce").dt.normalize()
    codes = _code6(t["종목코드"])
    out = when.groupby(codes.to_numpy()).min().dropna()
    return {str(k): pd.Timestamp(v) for k, v in out.items()}


def sleeve_positions(pos: pd.DataFrame, entries: dict) -> pd.DataFrame:
    """보유수량 표에서 퀀트 종목만, 처음 산 날부터 남깁니다."""
    if pos is None or pos.empty:
        return pd.DataFrame()
    keep = [c for c in pos.columns if c in entries]
    out = pos[keep].copy()
    for c in keep:
        out.loc[out.index < entries[c], c] = 0.0
    return out


def sleeve_flows(pos_q: pd.DataFrame, trades: pd.DataFrame, account: str,
                 px: pd.DataFrame, value_index) -> pd.Series:
    """스냅샷 사이 보유수량 변화로 현금흐름을 만듭니다.

    수량이 늘거나 준 만큼을 그 사이 체결가로 셉니다. 체결 기록이 없거나
    맞지 않으면(방향이 반대, 수량이 더 많음, 체결가가 그날 종가와 50% 넘게
    다름) **그 스냅샷 날의 종가**로 셉니다 — 그 거래로는 손익을 만들지
    않는다는 뜻입니다. 체결내역을 빠뜨리거나 오타가 나도 수익률이 튀지
    않습니다 (2026-11-28 실측: 은진 체결내역의 뉴파워프라즈마 체결단가가
    9,100원 대신 91,000원으로 적혀 -813,400원 손실로 잡혔습니다).

    현금흐름은 그 스냅샷이 평가액에 반영되는 첫 거래일에 놓습니다
    (align_flows와 같은 규칙).
    """
    out = pd.Series(dtype="float64")
    if pos_q is None or pos_q.empty or len(pos_q) < 2 or px is None or px.empty:
        return out
    idx = pd.DatetimeIndex(value_index).sort_values()
    if not len(idx):
        return out

    fills = pd.DataFrame()
    if trades is not None and not trades.empty:
        t = trades[trades["계좌"].astype(str) == str(account)].copy()
        pxf = pd.to_numeric(t.get("체결가"), errors="coerce")
        qf = pd.to_numeric(t.get("체결수량"), errors="coerce")
        ok = pxf.notna() & qf.notna() & (qf > 0)
        t = t[ok]
        if len(t):
            sign = np.where(t["구분"].astype(str).str.contains(
                "|".join(SELL_WORDS), na=False), -1.0, 1.0)
            fills = pd.DataFrame({
                "c": _code6(t["종목코드"]).to_numpy(),
                "d": pd.to_datetime(t["체결일"], errors="coerce").dt.normalize().to_numpy(),
                "q": sign * qf[ok].to_numpy(),
                "p": pxf[ok].to_numpy()})

    ff = px.ffill()
    snaps = pos_q.index.sort_values()
    acc: dict = {}
    for prev, s in zip(snaps[:-1], snaps[1:]):
        k = idx.searchsorted(s, side="left")
        if k >= len(idx):
            continue                          # 평가액이 아직 모르는 스냅샷
        d = idx[k]
        upto = ff.loc[:s]
        if not len(upto):
            continue
        close = upto.iloc[-1]
        dq = pos_q.loc[s] - pos_q.loc[prev]
        for c, q in dq[dq.abs() > 1e-9].items():
            ref = close.get(c)
            if ref is None or not np.isfinite(ref) or ref <= 0:
                continue                      # 가격을 모르면 평가액에도 없습니다
            amt, fq = 0.0, 0.0
            if len(fills):
                f = fills[(fills["c"] == c) & (fills["d"] > prev) & (fills["d"] <= s)]
                f = f[(f["p"] / ref - 1).abs() <= FILL_PRICE_GAP]
                if len(f):
                    nq = float(f["q"].sum())
                    if np.sign(nq) == np.sign(q) and abs(nq) <= abs(q) + 1e-9:
                        fq, amt = nq, float((f["q"] * f["p"]).sum())
            amt += (q - fq) * float(ref)
            acc[d] = acc.get(d, 0.0) + amt
    if not acc:
        return out
    return pd.Series(acc).sort_index()


def sleeve_twr(pos: pd.DataFrame, trades: pd.DataFrame, account: str,
               px: pd.DataFrame) -> pd.DataFrame:
    """퀀트로 산 종목만의 시간가중수익률. twr()와 같은 열."""
    pos_q = sleeve_positions(pos, entry_dates(trades, account))
    if pos_q.empty:
        return twr(pd.Series(dtype="float64"))
    value = daily_value(pos_q, px)
    value = value[value.cumsum() > 0]         # 첫 퀀트 종목이 들어온 날부터
    if value.empty:
        return twr(value)
    flows = sleeve_flows(pos_q, trades, account, px, value.index)
    out = twr(value, flows)
    # 그날 들고 있던 퀀트 종목 수 — 신뢰 점검이 '몇 종목짜리 바구니인가'를
    # 보고 하루 변동 허용폭을 정합니다 (twr_trust 참고).
    n = (pos_q > 0).sum(axis=1)
    out["종목수"] = (n.reindex(n.index.union(out.index)).ffill()
                   .reindex(out.index).fillna(0).astype(int))
    return out


def twr_trust(t: pd.DataFrame, *, band: float = 0.08) -> dict:
    """이 시간가중수익률을 믿어도 되는가.

    TWR은 `(평가액 - 그날 입출금) / 어제 평가액`입니다. 입출금이 원장에
    안 들어와 있으면 **주식을 산 것이 수익으로 계산됩니다.** 2026-10-21
    실측: 분할 진입 중이던 배우자 계좌가 9일에 +93.57%로 찍혔는데 실제
    손익은 -145,625원이었습니다. 체결내역의 체결일이 '파일을 넣은 날'로
    찍혀 측정 구간 밖으로 빠져 있었던 탓입니다.

    그래서 숫자를 내기 전에 되묻습니다 — 하루 평가액이 band(기본 8%)보다
    크게 움직였는데 그날 입출금이 0이면, 설명되지 않은 점프입니다. 하루에
    8%는 100종목 포트폴리오가 주가만으로 움직이기 어려운 폭입니다.

    돌려주는 것: {"신뢰": bool, "점프일수": n, "점프합": 금액, "날짜": [Timestamp],
                 "사유": str}
    """
    out = {"신뢰": True, "점프일수": 0, "점프합": 0.0, "날짜": [], "사유": ""}
    if t is None or t.empty or len(t) < 2:
        out["신뢰"] = False
        out["사유"] = "거래일이 2일 미만 — 아직 재질 수 없습니다"
        return out
    v = pd.to_numeric(t["평가액"], errors="coerce")
    f = pd.to_numeric(t["순입출금"], errors="coerce").fillna(0.0)
    prev = v.shift(1)

    # **잔차로 판정합니다.** 평가액 변화에서 그날 현금흐름을 걷어낸 나머지가
    # 그날의 진짜 수익입니다. 그게 하루 band(기본 8%)를 넘으면 설명이 안 되는
    # 것입니다 — 100종목 포트폴리오가 주가만으로 하루 8%를 움직이기는
    # 어렵습니다.
    #
    # 예전에는 `(점프가 큰데) 흐름이 작으면` 의심했습니다. 그래서 **흐름이
    # 크면 무조건 통과**시켰는데, 흐름이 큰 것 자체가 거짓 수익의 재료였습니다
    # (2026-11-11 실측: 11/04에 평가액 +3,236인데 흐름 -7,311 → 잔차
    # +10,547 = 직전 평가액의 54%. 예전 판정은 "흐름이 크니 설명됨"으로
    # 통과시켜 +53%를 그대로 내보냈습니다). 방향과 크기를 같이 봐야 합니다.
    resid = (v - prev - f)
    # 종목이 적으면 주가만으로도 하루 8%를 넘게 움직입니다. 퀀트 종목만 재는
    # 곡선은 처음 몇 주가 몇 종목짜리라(상수 국장: 10월 첫 주 약 10종목,
    # 지수가 그 주 -11%) 정상적인 등락이 '설명 안 되는 점프'로 잡혔습니다
    # (2026-11-28 실측). 분산 효과만큼 넓힙니다: 100종목이면 8%, 25종목이면
    # 16%, 10종목이면 25%. '종목수' 열이 없으면 예전처럼 8% 하나입니다.
    lim = pd.Series(band, index=t.index, dtype="float64")
    if "종목수" in t.columns:
        n_prev = pd.to_numeric(t["종목수"], errors="coerce").shift(1)
        wide = band * np.sqrt(100.0 / n_prev.clip(lower=1))
        lim = wide.where(wide > band, band).fillna(band)
    unexplained = (resid.abs() > prev.abs() * lim).fillna(False)
    n = int(unexplained.sum())
    out["점프일수"] = n
    out["점프합"] = float(resid[unexplained].abs().sum())
    out["날짜"] = list(t.index[unexplained])
    if n:
        out["신뢰"] = False
        days = ", ".join(f"{d:%m/%d}" for d in t.index[unexplained][:4])
        out["사유"] = (
            f"현금흐름으로 설명되지 않는 평가액 변화 {n}일 ({days}"
            f"{' …' if n > 4 else ''}, 합 {out['점프합']:,.0f}). "
            f"체결내역이 원장에 안 들어왔거나, 체결일이 틀렸거나, 보유목록이 "
            f"일부만 올라왔을 때 생깁니다 — 그만큼이 수익으로 계산됩니다.")
    return out


def trust_brief(trust: dict | None) -> str:
    """twr_trust 결과를 표 한 칸에 들어갈 길이로 줄입니다.

    요약 표의 칸은 좁아서 twr_trust의 '사유' 전문이 들어가지 않습니다.
    그렇다고 사유를 빼면 '측정 전'과 구분이 안 됩니다(2026-11-13 실측:
    배우자 계좌가 입출금누락으로 숨겨졌는데 표에는 '측정 전'으로만
    보였습니다). 날짜와 금액만 남깁니다 — 무엇을 고칠지는 그걸로 압니다.
    """
    if not trust or trust.get("신뢰", True):
        return ""
    days = trust.get("날짜") or []
    if not days:
        return str(trust.get("사유") or "")[:40]
    shown = ", ".join(f"{pd.Timestamp(d):%m/%d}" for d in days[:3])
    more = f" 외 {len(days) - 3}일" if len(days) > 3 else ""
    return (f"설명 안 되는 평가액 변화 {shown}{more} "
            f"(합 {float(trust.get('점프합') or 0):,.0f})")


def index_benchmark(px: pd.DataFrame, shares: pd.Series, *,
                    start=None, end=None, top_n: int = INDEX_N) -> pd.DataFrame:
    """시총 상위 top_n 시총가중 지수 (백테스트의 '지수 벤치마크'와 같은 정의).

    가중치는 start 시점 시총으로 한 번 정하고 고정합니다 — 매일 다시 정하면
    상승한 종목으로 비중이 옮겨가 지수가 실제보다 좋아 보입니다.
    """
    if px.empty or not len(shares):
        return pd.DataFrame(columns=["일수익률", "누적"])
    w = px.loc[:start] if start is not None else px
    w = w.ffill()
    if not len(w):
        return pd.DataFrame(columns=["일수익률", "누적"])
    mc = (w.iloc[-1] * shares.reindex(px.columns)).replace(
        [np.inf, -np.inf], np.nan).dropna()
    if not len(mc):
        return pd.DataFrame(columns=["일수익률", "누적"])
    big = mc.nlargest(min(top_n, len(mc))).index
    sl = px.loc[(px.index >= pd.Timestamp(start)) if start is not None
                else slice(None)]
    if end is not None:
        sl = sl.loc[sl.index <= pd.Timestamp(end)]
    sl = sl[big].ffill()
    if len(sl) < 2:
        return pd.DataFrame({"일수익률": [0.0] * len(sl), "누적": [1.0] * len(sl)},
                            index=sl.index)
    wt = mc.reindex(big)
    wt = wt / wt.sum()
    rets = sl.pct_change(fill_method=None).fillna(0.0)
    r = (rets * wt).sum(axis=1)
    r.iloc[0] = 0.0
    return pd.DataFrame({"일수익률": r, "누적": (1 + r).cumprod()})


# ── 종목별 손익 ─────────────────────────────────────────────────────
def latest_names(account: str, *tables: pd.DataFrame) -> dict:
    """종목코드 → **가장 최근** 기록의 종목명 (보유목록·원장 중 날짜가 늦은 쪽).

    상호가 바뀌면 증권사 파일이 먼저 바뀝니다 — 동국제약 → DK센텔리안은
    12/11 보유목록까지 옛 이름, 12/18부터 새 이름이었습니다 (2026-12-20 실측).
    예전에는 처음 본 이름을 끝까지 써서 화면에 옛 이름이 남았습니다.
    """
    parts = []
    for df in tables:
        if df is None or df.empty or "종목명" not in df.columns:
            continue
        d = (df[df["계좌"].astype(str) == str(account)]
             if "계좌" in df.columns else df)
        if d.empty:
            continue
        day = pd.to_datetime(d["기준일"], errors="coerce")
        if "체결일" in d.columns:
            day = pd.to_datetime(d["체결일"], errors="coerce").fillna(day)
        parts.append(pd.DataFrame({"c": _code6(d["종목코드"]).to_numpy(),
                                   "d": day.to_numpy(),
                                   "n": d["종목명"].astype(str).str.strip().to_numpy()}))
    if not parts:
        return {}
    x = pd.concat(parts, ignore_index=True)
    x = x[~x["n"].isin(["", "nan", "None", "<NA>"])]
    # 종목명 칸에 코드가 들어간 줄은 이름이 아닙니다 (10/30 원장의 우리산업홀딩스가
    # '072470'으로 적혀 화면에 코드가 떴습니다 — 2026-12-21 실측).
    x = x[~x["n"].str.fullmatch(r"[0-9A-Za-z]?\d{5,6}")]
    x = x.sort_values("d", kind="stable", na_position="first")
    return x.groupby("c")["n"].last().to_dict()


# ── 무상증자·분할·병합 (config.KOR_CORP_ACTIONS) ───────────────────
def _ca_items(actions: dict | None):
    for code, a in (actions or {}).items():
        try:
            f = float(a["배수"])
            ex = pd.Timestamp(a["권리락"]).normalize()
            new = pd.Timestamp(a.get("신주상장") or a["권리락"]).normalize()
        except (KeyError, TypeError, ValueError):
            continue
        if f > 0 and abs(f - 1) > 1e-9:
            yield str(code).zfill(6) if str(code).isdigit() else str(code), f, ex, new


def apply_corp_actions(trades: pd.DataFrame, holdings_log: pd.DataFrame,
                       actions: dict | None) -> tuple[pd.DataFrame, pd.DataFrame]:
    """체결·보유목록을 수정주가와 같은 기준으로 (원본은 그대로, 사본을 돌려줌).

      권리락 전 체결      수량 ×배수, 가격 ÷배수
      권리락 전 보유목록   수량 ×배수 (평가금액은 그대로 — 그때 가격 그대로라 맞음)
      권리락~신주상장     수량 ×배수, 평가금액 ×배수 (새 주식이 아직 안 들어옴)
      신주상장 뒤         그대로
    날짜는 체결일(없으면 기준일)·보유목록 기준일로 봅니다.
    """
    items = list(_ca_items(actions))
    if not items:
        return trades, holdings_log
    t = trades.copy() if trades is not None else trades
    h = holdings_log.copy() if holdings_log is not None else holdings_log
    if t is not None and len(t):
        codes = _code6(t["종목코드"])
        day = pd.to_datetime(t["기준일"], errors="coerce")
        if "체결일" in t.columns:
            day = pd.to_datetime(t["체결일"], errors="coerce").fillna(day)
        day = day.dt.normalize()
        for c, f, ex, _ in items:
            m = (codes == c) & (day < ex)
            if not m.any():
                continue
            for col in ("체결가", "주가"):
                if col in t.columns:
                    t.loc[m, col] = pd.to_numeric(t.loc[m, col], errors="coerce") / f
            for col in ("체결수량", "수량"):
                if col in t.columns:
                    t.loc[m, col] = pd.to_numeric(t.loc[m, col], errors="coerce") * f
    if h is not None and len(h):
        codes = _code6(h["종목코드"])
        day = pd.to_datetime(h["기준일"], errors="coerce").dt.normalize()
        for c, f, ex, new in items:
            pre = (codes == c) & (day < ex)
            wait = (codes == c) & (day >= ex) & (day < new)
            if "수량" in h.columns:
                h.loc[pre | wait, "수량"] = pd.to_numeric(h.loc[pre | wait, "수량"],
                                                         errors="coerce") * f
            if "평가금액" in h.columns:
                h.loc[wait, "평가금액"] = pd.to_numeric(h.loc[wait, "평가금액"],
                                                     errors="coerce") * f
    return t, h


def normalize_prices(px: pd.DataFrame, actions: dict | None) -> pd.DataFrame:
    """등록된 종목의 주가표에서 권리락 전 '옛 기준' 구간을 수정주가로 맞춥니다.

    일간 실행이 최근 10일만 다시 받아 생긴 이음매(kor_price.repair_breaks가
    다음 실행에서 고침)든, 주가가 처음부터 수정 전 값이든, 권리락 전 어디에서
    배수만큼 뛰는 곳이 있으면 그 앞을 ÷배수 합니다. 이미 한 기준이면 그대로.
    """
    items = list(_ca_items(actions))
    if px is None or px.empty or not items:
        return px
    out = px.copy()
    for c, f, ex, _ in items:
        if c not in out.columns:
            continue
        s = out[c].dropna()
        if s.empty:
            continue
        # 권리락 전 마지막 날 + 권리락 첫날까지 보고, 이웃한 두 날 사이 배수만큼 뛴 곳
        upto = s[s.index <= s.index[s.index >= ex].min()] if (s.index >= ex).any() else s
        ratio = upto / upto.shift(-1)
        lo, hi = (f ** 0.5, None) if f > 1 else (None, f ** 0.5)
        jump = ratio[ratio > lo] if lo else ratio[ratio < hi]
        jump = jump[(jump.index < ex) & (jump.index >= ex - pd.Timedelta(days=60))]
        if len(jump):
            cut = jump.index.max()
            out.loc[out.index <= cut, c] = out.loc[out.index <= cut, c] / f
    return out


QTY_FIX_TOL = 0.01      # 평가금액 ÷ 종가가 정수에서 이만큼 안쪽이면 '딱 맞는다'
QTY_FIX_RATIO = 1.25    # 수량 칸과 이만큼 넘게 달라야 (주가 몇 % 움직임과 구별)
QTY_FIX_RUNS = 2        # 같은 어긋남이 이만큼 이상의 보유목록에서 반복돼야


def fix_holdings_qty(holdings_log: pd.DataFrame, px: pd.DataFrame | None
                     ) -> tuple[pd.DataFrame, list]:
    """보유목록의 **수량 칸**이 평가금액과 안 맞으면 평가금액 쪽을 따릅니다.

    왜 (2026-12-21 실측): 은진 헥토이노베이션은 10/23~12/11 보유목록 8번 모두
    수량 7주인데 평가금액은 매번 정확히 14주 × 그날 종가였습니다(14주를 사서
    12/17에 7주를 팔았음). 상수 한양이엔지도 11/28 3주를 더 산 뒤 수량 칸은
    10주 그대로, 평가금액은 4번 모두 13주였습니다. 수량 칸만 믿으면 처음 산 7주가 사라지고, 12/17에
    판 7주가 '안 판 것'으로 맞춰져 남은 7주의 원가가 12/20 종가가 됩니다.

    평가금액 ÷ 그날 종가가 (1) 정수 N에 1% 안으로 딱 맞고 (2) 수량 칸과 1.25배
    넘게 다르고 (3) 같은 (수량, N) 어긋남이 두 번 이상 반복될 때만 고칩니다.
    한 번뿐인 어긋남은 평가금액 오타일 수 있어 건드리지 않습니다(실측: 상수
    인피니트헬스케어 10/23 33,560원 = 333,560의 0 하나 빠짐 → 3.1주라 안 고침).
    주가가 매주 다른데 평가금액 오타가 매번 같은 주식수를 가리킬 수는 없습니다.

    주가는 normalize_prices·apply_corp_actions를 거친 같은 기준이어야 합니다.
    돌려주는 것: (고친 보유 기록, [{계좌, 종목코드, 종목명, 기준일, 수량칸, 평가금액기준}])
    """
    if holdings_log is None or holdings_log.empty or px is None or not len(px) \
            or "수량" not in holdings_log.columns:
        return holdings_log, []
    h = holdings_log.copy()
    d = pd.to_datetime(h["기준일"], errors="coerce")
    c = _code6(h["종목코드"])
    q = pd.to_numeric(h["수량"], errors="coerce")
    v = pd.to_numeric(h["평가금액"], errors="coerce")
    ff = px.sort_index().ffill()
    close = []
    for d_, c_ in zip(d, c):
        if c_ not in ff.columns or pd.isna(d_):
            close.append(np.nan)
            continue
        s_ = ff[c_].loc[:d_]
        close.append(float(s_.iloc[-1]) if len(s_) and pd.notna(s_.iloc[-1]) else np.nan)
    close = np.asarray(close, dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        implied = v.to_numpy(dtype=float) / close
    n_ = np.round(implied)
    qa = q.to_numpy(dtype=float, copy=True)      # 고치기 전 값 (보고용)
    with np.errstate(divide="ignore", invalid="ignore"):
        cand = (np.isfinite(implied) & np.isfinite(qa) & (qa > 0) & (n_ >= 1)
                & (np.abs(implied - n_) <= QTY_FIX_TOL * n_) & (n_ != qa)
                & (np.maximum(n_, qa) / np.minimum(n_, qa) >= QTY_FIX_RATIO))
    if not cand.any():
        return holdings_log, []
    acct = h["계좌"].astype(str).to_numpy()
    key = pd.Series([(a_, c_, q_, m_) if ok else None
                     for a_, c_, q_, m_, ok in zip(acct, c, qa, n_, cand)], index=h.index)
    runs = key.dropna().value_counts()
    keep = key.map(lambda k: k is not None and runs.get(k, 0) >= QTY_FIX_RUNS).astype(bool)
    if not keep.any():
        return holdings_log, []
    h.loc[keep, "수량"] = n_[keep.to_numpy()]
    fixes = [{"계좌": acct[i], "종목코드": c.iloc[i],
              "종목명": str(h["종목명"].iloc[i]) if "종목명" in h.columns else "",
              "기준일": d.iloc[i], "수량칸": float(qa[i]), "평가금액기준": float(n_[i]),
              "평가금액": float(v.iloc[i]), "종가": float(close[i])}
             for i in np.flatnonzero(keep.to_numpy())]
    return h, fixes


def _fill_ref_close(t: pd.DataFrame, px: pd.DataFrame | None) -> pd.Series:
    """원장 각 줄의 체결일(없으면 기준일) 종가 — 그날 장이 없으면 그 전 종가."""
    out = pd.Series(np.nan, index=t.index, dtype="float64")
    if px is None or px.empty or t.empty:
        return out
    ff = px.sort_index().ffill()
    day = pd.to_datetime(t.get("체결일"), errors="coerce")
    day = day.fillna(pd.to_datetime(t["기준일"], errors="coerce")).dt.normalize()
    codes = _code6(t["종목코드"])
    for i, c, d in zip(t.index, codes, day):
        if c in ff.columns and pd.notna(d):
            s = ff.loc[:d, c].dropna()
            if len(s):
                out[i] = float(s.iloc[-1])
    return out


def _guard_fill_prices(t: pd.DataFrame, px: pd.DataFrame | None) -> pd.Series:
    """체결가 — 그날 종가와 FILL_PRICE_GAP보다 다르면 그날 종가로 바꾼 값."""
    p = pd.to_numeric(t.get("체결가"), errors="coerce")
    ref = _fill_ref_close(t, px)
    bad = p.notna() & ref.notna() & ((p / ref - 1).abs() > FILL_PRICE_GAP)
    return p.where(~bad, ref)


def suspect_fills(trades: pd.DataFrame, account: str,
                  px: pd.DataFrame | None) -> pd.DataFrame:
    """체결단가가 그날 종가와 FILL_PRICE_GAP(50%)보다 다른 체결 — 오타 의심.

    계산은 그날 종가로 대신하지만(_guard_fill_prices), 원장에는 틀린 값이
    그대로 남습니다. 화면에 띄워 증권사 체결가로 고쳐 올리게 하려는 목록입니다.
    """
    cols = ["기준일", "체결일", "구분", "종목코드", "종목명", "체결가",
            "체결수량", "그날종가", "배율"]
    if trades is None or trades.empty or px is None or px.empty:
        return pd.DataFrame(columns=cols)
    t = trades[trades["계좌"].astype(str) == str(account)]
    p = pd.to_numeric(t.get("체결가"), errors="coerce")
    t = t[p.notna()]
    if t.empty:
        return pd.DataFrame(columns=cols)
    p = pd.to_numeric(t["체결가"], errors="coerce")
    ref = _fill_ref_close(t, px)
    bad = ref.notna() & ((p / ref - 1).abs() > FILL_PRICE_GAP)
    if not bad.any():
        return pd.DataFrame(columns=cols)
    out = t[bad].copy()
    out["종목코드"] = _code6(out["종목코드"])
    out["그날종가"] = ref[bad]
    out["배율"] = p[bad] / ref[bad]
    for c in cols:
        if c not in out.columns:
            out[c] = np.nan
    return out[cols].sort_values("기준일").reset_index(drop=True)


def quant_avg_cost(money: dict | None) -> dict:
    """account_pnl 결과에서 지금 들고 있는 **퀀트 종목**의 평단 (이동평균).

    증권사처럼 살 때만 평단이 바뀌고 팔 때는 그대로인 방식이고, 수량은
    보유목록에 맞춰져 있습니다. position_pnl에 넘겨 '종목별 손익'·'아픈
    손가락'의 평단으로 씁니다 (2026-12-20: 판 뒤 다시 산 종목이 옛 매수까지
    섞여 효성 134,150원 — 실제 지금 1주는 149,600원).
    """
    df = (money or {}).get("종목별")
    if df is None or not len(df):
        return {}
    h = df[(df["구분"] == "퀀트") & (df["보유수량"] > 0) & df["평단"].notna()]
    return {str(c): float(v) for c, v in zip(h["종목코드"], h["평단"])}


def position_pnl(trades: pd.DataFrame, holdings_log: pd.DataFrame,
                 px: pd.DataFrame, account: str, *,
                 cost_basis: pd.Series | None = None,
                 avg_override: dict | None = None) -> pd.DataFrame:
    """지금 들고 있는 종목의 평단·현재가·손익.

    평단은 원장의 체결 기록에서 계산합니다. avg_override(종목코드 → 평단)를
    주면 그 종목은 그걸 씁니다 — 퀀트 종목은 quant_avg_cost로 보유목록에
    맞춘 이동평균을 넘깁니다. 원장이 생기기 전부터 들고 있던
    종목은 체결 기록이 없어 평단을 알 수 없습니다 — cost_basis(종목코드 →
    매입단가)를 주면 그걸 씁니다. 둘 다 없으면 '원가미상'으로 남기고 손익을
    비웁니다. 모르는 값을 0이나 현재가로 채우면 전체 손익이 조용히 틀립니다.
    """
    pos = positions_timeline(holdings_log, account, px)
    if pos.empty:
        return pd.DataFrame()
    qty = pos.iloc[-1].dropna()
    qty = qty[qty > 0]
    if not len(qty):
        return pd.DataFrame()

    t = trades[trades["계좌"].astype(str) == str(account)].copy() \
        if not trades.empty else trades
    avg: dict[str, float] = {}
    if len(t):
        # 체결단가 오타(0 하나 더)는 그날 종가로 셉니다 — 수익률·매매 수익과
        # 같은 규칙(FILL_PRICE_GAP). 2026-12-10 실측: 혜인 11주를 7,4xx원에
        # 샀는데 74,000원으로 올라가 평단이 23,554원이 되고, '아픈 손가락'에
        # -73.3%로 떴습니다.
        p = _guard_fill_prices(t, px)
        q = pd.to_numeric(t.get("체결수량"), errors="coerce")
        kind = t["구분"].astype(str)
        buy = (p.notna() & q.notna() & (q > 0)
               & kind.str.contains("|".join(BUY_WORDS), na=False))
        b = t[buy].copy()
        if len(b):
            b["_코드"] = _code6(b["종목코드"])
            b["_금액"] = p[buy].to_numpy() * q[buy].to_numpy()
            b["_수량"] = q[buy].to_numpy()
            g = b.groupby("_코드")[["_금액", "_수량"]].sum()
            avg = (g["_금액"] / g["_수량"]).to_dict()

    if avg_override:
        avg.update({str(k): float(v) for k, v in avg_override.items()
                    if v is not None and np.isfinite(v)})
    last = px.ffill().iloc[-1] if len(px) else pd.Series(dtype="float64")
    names = latest_names(account, holdings_log, trades)

    rows = []
    for code, n in qty.items():
        cur = last.get(code)
        base = avg.get(code)
        if base is None and cost_basis is not None:
            v = cost_basis.get(code)
            base = float(v) if v is not None and np.isfinite(v) else None
         # 원가를 모르면 손익을 비웁니다 — 추정해서 채우지 않습니다.
        pl = ((cur - base) * n if (base and cur and np.isfinite(cur)) else np.nan)
        rows.append({
            "종목코드": code, "종목명": names.get(code, ""), "수량": float(n),
            "평단": base, "현재가": float(cur) if cur and np.isfinite(cur) else np.nan,
            "평가금액": (float(cur) * float(n)
                     if cur and np.isfinite(cur) else np.nan),
            "손익": pl,
            "수익률": (pl / (base * n) if (base and np.isfinite(pl)) else np.nan),
            "원가출처": ("원장" if code in avg else
                     ("입력" if base is not None else "원가미상")),
        })
    out = pd.DataFrame(rows)
    return out.sort_values("손익", ascending=False, na_position="last")


def ledger_pnl(trades: pd.DataFrame, account: str, px: pd.DataFrame, *,
               cost_basis: pd.Series | None = None) -> dict:
    """원장만으로 실현·미실현 손익을 셉니다 — **예수금을 몰라도 계산됩니다.**

    종목별로 체결 기록을 시간순으로 걸으며 평단과 수량을 유지하고, 팔 때마다
    (매도가 - 평단) × 수량을 실현손익으로 적립합니다. 남은 수량은 마지막
    종가로 미실현손익을 냅니다. 평가액 스냅샷도, 현금흐름 정렬도 필요 없어서
    (보유목록이 늦게 올라오거나 예수금 줄이 없어도) 흔들리지 않습니다.

    **원가미상은 추정하지 않습니다.** 원장에 매입 기록이 없는 종목을 판
    경우(원장이 생기기 전부터 들고 있던 종목)는 분자·분모 모두에서 빼고,
    몇 종목·얼마를 팔았는지만 돌려줍니다. 모르는 매입가를 0이나 매도가로
    채우면 전체 손익이 조용히 틀립니다. cost_basis(종목코드 → 매입단가)를
    주면 그걸 씁니다.

    돌려주는 것
        실현손익 / 미실현손익 / 손익 (= 둘의 합)
        원가미상_매도종목 · 원가미상_매도금액 · 원가미상_보유종목
        종목별: 종목코드·종목명·상태(보유/정리)·실현손익·미실현손익·손익…
    """
    out = {"실현손익": 0.0, "미실현손익": 0.0, "손익": 0.0,
           "원가미상_매도종목": 0, "원가미상_매도금액": 0.0,
           "원가미상_보유종목": 0, "종목별": pd.DataFrame()}
    if trades is None or trades.empty:
        return out
    t = trades[trades["계좌"].astype(str) == str(account)].copy()
    if t.empty:
        return out
    p = pd.to_numeric(t.get("체결가"), errors="coerce")
    q = pd.to_numeric(t.get("체결수량"), errors="coerce")
    ok = p.notna() & q.notna() & (q > 0)
    t, p, q = t[ok], p[ok], q[ok]
    if t.empty:
        return out
    t["_가"] = p.to_numpy()
    t["_수"] = q.to_numpy()
    t["_코드"] = _code6(t["종목코드"])
    t["_일"] = pd.to_datetime(t.get("체결일"), errors="coerce")
    kind = t["구분"].astype(str)
    t["_매도"] = kind.str.contains("|".join(SELL_WORDS), na=False)
    t["_매수"] = kind.str.contains("|".join(BUY_WORDS), na=False)
    t = t[t["_매도"] | t["_매수"]]
    if t.empty:
        return out
    # 같은 날 매도와 매수가 섞여 있으면 **매도를 먼저** 봅니다. 리밸런싱은
    # 판 돈으로 사는 것이고, 매수를 먼저 보면 그날 평단이 희석된 채로
    # 실현손익이 계산됩니다.
    t = t.sort_values(["_일", "_매도"], ascending=[True, False],
                      kind="stable")

    last = (px.ffill().iloc[-1] if px is not None and len(px)
            else pd.Series(dtype="float64"))
    cb = (cost_basis if cost_basis is not None else pd.Series(dtype="float64"))
    names = latest_names(account, trades)

    rows = []
    for code, g in t.groupby("_코드", sort=True):
        qty = 0.0
        cost = 0.0          # 보유분의 매입원가 합
        real = 0.0
        sold_amt = 0.0
        unk_qty = 0.0
        unk_amt = 0.0
        for _, r in g.iterrows():
            px_, n_ = float(r["_가"]), float(r["_수"])
            if r["_매도"]:
                if qty <= 0 and code in cb.index and pd.notna(cb.get(code)):
                    # 매입단가를 따로 주셨으면 그걸로 원가를 세웁니다
                    qty, cost = n_, float(cb[code]) * n_
                avail = min(n_, qty)
                if avail > 0:
                    avg = cost / qty
                    real += (px_ - avg) * avail
                    cost -= avg * avail
                    qty -= avail
                    sold_amt += px_ * avail
                if n_ - avail > 1e-9:
                    unk_qty += n_ - avail
                    unk_amt += px_ * (n_ - avail)
            else:
                qty += n_
                cost += px_ * n_
        cur = last.get(code)
        avg = (cost / qty) if qty > 0 else float("nan")
        unreal = ((float(cur) - avg) * qty
                  if qty > 0 and cur is not None and pd.notna(cur)
                  and pd.notna(avg) else float("nan"))
        rows.append({
            "종목코드": code, "종목명": names.get(code, ""),
            "상태": "보유" if qty > 0 else "정리",
            "보유수량": qty, "평단": avg,
            "현재가": float(cur) if cur is not None and pd.notna(cur) else float("nan"),
            "실현손익": real if (real or sold_amt) else float("nan"),
            "미실현손익": unreal,
            "손익": (0.0 if pd.isna(real) else real)
                  + (0.0 if pd.isna(unreal) else unreal),
            "매도금액": sold_amt,
            "원가미상_매도수량": unk_qty, "원가미상_매도금액": unk_amt,
        })
    df = pd.DataFrame(rows)
    if df.empty:
        return out
    # 원가미상 매도만 있는 종목은 손익을 0으로 두지 않고 비웁니다
    only_unk = (df["원가미상_매도수량"] > 0) & (df["매도금액"] <= 0) & \
               (df["보유수량"] <= 0)
    df.loc[only_unk, "손익"] = float("nan")
    out["실현손익"] = float(df["실현손익"].sum(skipna=True))
    out["미실현손익"] = float(df["미실현손익"].sum(skipna=True))
    out["손익"] = out["실현손익"] + out["미실현손익"]
    out["원가미상_매도종목"] = int((df["원가미상_매도수량"] > 0).sum())
    out["원가미상_매도금액"] = float(df["원가미상_매도금액"].sum())
    out["원가미상_보유종목"] = int(((df["보유수량"] > 0)
                              & df["평단"].isna()).sum())
    out["종목별"] = df.sort_values("손익", ascending=False,
                                na_position="last").reset_index(drop=True)
    return out


def cost_basis_return(pnl: pd.DataFrame) -> dict:
    """평단 기준 수익률 = 합계 손익 ÷ 합계 투자원금.

    왜 이것도 필요한가: 시간가중수익률(TWR)은 **거래일 두 개**가 있어야
    나옵니다. 첫 주에는 재동기화가 한 번뿐이라 아무 숫자도 못 보여주는데,
    평단과 현재가는 첫날부터 있으니 이건 바로 계산됩니다. 주가가 갱신될
    때마다 매일 바뀝니다.

    TWR과 다른 측정입니다 — 입금 시점을 고려하지 않고 '산 값 대비 지금'만
    봅니다. 그래서 화면에서 둘을 섞지 않고 어느 쪽인지 밝혀 적습니다.
    원가를 모르는 종목은 분모·분자 모두에서 빠집니다.
    """
    if pnl is None or pnl.empty or "손익" not in pnl.columns:
        return {}
    ok = pnl[pnl["손익"].notna()]
    if ok.empty:
        return {}
    원금 = float((ok["평단"] * ok["수량"]).sum())
    손익 = float(ok["손익"].sum())
    if 원금 <= 0:
        return {}
    return {"원금": 원금, "손익": 손익, "수익률": 손익 / 원금,
            "종목수": int(len(ok)), "이긴종목": int((ok["손익"] > 0).sum())}


# ── 돈으로 — 매매 수익과 계좌 수익 ─────────────────────────────────
# 수익률(%)만으로는 '그래서 얼마를 벌었나'를 알 수 없습니다 (2026-12-08
# "실제 매매 수익과 계좌 수익도 눈에 잘 보이게"). 그래서 원장 체결가로
# 종목마다 실현·평가손익을 세고, 종목을 둘로 나눕니다.
#   퀀트 — 원장에 '매수'가 있는 종목 (수익률과 같은 범위, entry_dates)
#   기존 — 측정 시작 때 이미 들고 있던 종목
# 매매 수익 = 퀀트, 계좌 수익 = 퀀트 + 기존. 기존 종목은 매입단가를 모르므로
# **첫 보유 스냅샷의 평가액을 원가로** 봅니다 — '측정을 시작한 뒤로 계좌가
# 얼마나 벌었나'입니다. 은진처럼 원래 들고 있던 종목이 없으면 두 숫자가
# 같아야 하고, 같습니다 (보유 평가액 곡선으로 따로 세면 스냅샷 시점 때문에
# 은진 국장이 -268,074원 대 -167,714원으로 갈렸습니다, 2026-12-08 실측).
def account_pnl(trades: pd.DataFrame, holdings_log: pd.DataFrame, account: str,
                px: pd.DataFrame, entries: dict | None = None) -> dict:
    """계좌의 매매 수익(퀀트 종목)과 계좌 수익(기존 종목 포함), 원장 체결가로.

    종목마다 시간순으로 평단과 수량을 들고 갑니다.
      출발 — 첫 스냅샷(측정 시작)에 있던 수량. 그날까지 원장에 체결된 매수는
             체결가로, 나머지(원래 들고 있던 주식)는 그날 평가액/수량으로.
             그날까지의 매도는 측정 전 일이라 셈하지 않습니다.
      그 뒤 — 매수는 평단에 섞고, 매도는 (매도가 - 평단) × 수량을 실현손익으로.
      지금 — 남은 수량 × (마지막 종가 - 평단)이 평가손익.
    체결가가 그날 종가와 FILL_PRICE_GAP(50%)보다 다르면 오타로 보고 그날
    종가로 셉니다 (sleeve_flows와 같은 규칙 — 91,000원/9,100원 사고).
    가진 것보다 많이 판 부분은 원가를 몰라 빼고 '원가미상'으로 셉니다.

    돌려주는 것
        퀀트 / 기존 / 계좌: {"실현", "평가", "손익", "종목수"}
        시작일, 원가미상_매도종목, 원가미상_매도금액, 오타보정, 가격없음
        종목별: 종목코드·종목명·구분(퀀트/기존)·상태·보유수량·평단·현재가·
                실현손익·미실현손익·손익·매도금액·원가출처
    """
    def _bucket() -> dict:
        return {"실현": 0.0, "평가": 0.0, "손익": 0.0, "종목수": 0}

    out = {"퀀트": _bucket(), "기존": _bucket(), "계좌": _bucket(),
           "시작일": None, "원가미상_매도종목": 0, "원가미상_매도금액": 0.0,
           # 구분별 — 화면은 퀀트 몫만 보여 줍니다 (2026-12-11 "퀀트 이전꺼는 빼주세요")
           "원가미상": {"퀀트": [0, 0.0], "기존": [0, 0.0]},
           "오타보정": 0, "가격없음": 0, "종목별": pd.DataFrame()}
    entries = entries if entries is not None else entry_dates(trades, account)
    ff = (px.sort_index().ffill() if px is not None and len(px)
          else pd.DataFrame())
    last = ff.iloc[-1] if len(ff) else pd.Series(dtype="float64")

    def _close(code, day):
        if code not in ff.columns or day is None or pd.isna(day):
            return None
        upto = ff.loc[:pd.Timestamp(day), code].dropna()
        return float(upto.iloc[-1]) if len(upto) else None

    # ── 출발점: 첫 스냅샷 ──
    start: dict[str, tuple[float, float]] = {}       # 코드 → (수량, 단가)
    names: dict[str, str] = {}
    s0 = None
    if holdings_log is not None and not holdings_log.empty:
        hl = holdings_log[holdings_log["계좌"].astype(str) == str(account)].copy()
        if len(hl):
            hl["_d"] = pd.to_datetime(hl["기준일"]).dt.normalize()
            hl["_c"] = _code6(hl["종목코드"])
            s0 = hl["_d"].min()
            for _, r in hl[hl["_d"] == s0].iterrows():
                v = pd.to_numeric(r.get("평가금액"), errors="coerce")
                q = pd.to_numeric(r.get("수량"), errors="coerce")
                if not (pd.notna(v) and v > 0):
                    continue
                if not (pd.notna(q) and q > 0):
                    c0 = _close(r["_c"], s0)
                    if not c0:
                        continue
                    q = v / c0
                start[r["_c"]] = (float(q), float(v) / float(q))
    out["시작일"] = s0

    # ── 보유목록 = 수량의 기준 (2026-12-20 결정) ──
    # 보유목록은 증권사 앱과 종목마다 맞춰 보고 올리는 파일이라 수량은 이게
    # 가장 정확합니다. 체결내역은 '얼마에'만 알려 줍니다. 원장으로 굴린
    # 수량이 그날 보유목록과 다르면 차이를 맞춥니다 — 빠지거나 잘못 들어간
    # 체결 줄이 손익을 지어내지 못합니다.
    # 어느 값으로? 직전 보유목록 뒤에 그 종목 체결이 있었으면 **그 체결의
    # 수량이 틀린 것**으로 봅니다: 같은 방향이면 그 체결가로 더 사고/판 것,
    # 반대 방향이면 그 체결을 그만큼 되돌립니다(가짜 매수·매도의 손익 0).
    # 체결이 없었으면 그날 종가로 사고판 것으로 셉니다.
    # (2026-12-21: 헥토이노베이션은 14주를 샀는데 체결 줄이 7주 — 나머지
    #  7주도 10/23 체결가 12,870원에 산 것으로 맞춥니다.)
    # (실측: 은진 헥토이노베이션 '매도 7주' 체결 뒤에도 보유 7주,
    #  상수 한양이엔지 '매수 3주' 체결인데 보유는 계속 10주.)
    snaps: dict[pd.Timestamp, dict[str, float]] = {}
    out["보유맞춤"] = []
    if holdings_log is not None and not holdings_log.empty and s0 is not None:
        for d_, g_ in hl[hl["_d"] > s0].groupby("_d"):
            qd: dict[str, float] = {}
            for c_, q_ in zip(g_["_c"], pd.to_numeric(g_.get("수량"), errors="coerce")):
                qd[c_] = qd.get(c_, 0.0) + (float(q_) if pd.notna(q_) else np.nan)
            snaps[pd.Timestamp(d_)] = qd

    # ── 체결 ──
    fills = pd.DataFrame(columns=["c", "d", "q", "p", "sell"])
    if trades is not None and not trades.empty:
        t = trades[trades["계좌"].astype(str) == str(account)].copy()
        p = pd.to_numeric(t.get("체결가"), errors="coerce")
        q = pd.to_numeric(t.get("체결수량"), errors="coerce")
        kind = t["구분"].astype(str)
        sell = kind.str.contains("|".join(SELL_WORDS), na=False)
        buy = kind.str.contains("|".join(BUY_WORDS), na=False) & ~sell
        ok = p.notna() & q.notna() & (q > 0) & (sell | buy)
        t = t[ok]
        if len(t):
            d = pd.to_datetime(t.get("체결일"), errors="coerce")
            d = d.fillna(pd.to_datetime(t["기준일"], errors="coerce")).dt.normalize()
            fills = pd.DataFrame({"c": _code6(t["종목코드"]).to_numpy(),
                                  "d": d.to_numpy(), "q": q[ok].to_numpy(),
                                  "p": p[ok].to_numpy(), "sell": sell[ok].to_numpy()})
            fills = fills.sort_values(["d", "sell"], ascending=[True, False],
                                      kind="stable")

    def _fix(code, fp, day):
        ref = _close(code, day)
        if ref and abs(fp / ref - 1) > FILL_PRICE_GAP:
            out["오타보정"] += 1
            return ref
        return fp

    names.update(latest_names(account, holdings_log, trades))

    snap_codes = set().union(*[set(v) for v in snaps.values()]) if snaps else set()
    rows = []
    for code in sorted(set(start) | set(fills["c"]) | snap_codes):
        g = fills[fills["c"] == code]
        before = g[g["d"] <= s0] if s0 is not None else g.iloc[0:0]
        after = g[g["d"] > s0] if s0 is not None else g
        qty = cost = 0.0
        src = "원장"
        if code in start:
            q0, p0 = start[code]
            # 시작 수량 중 원장에 체결가가 있는 매수분은 체결가로, 나머지는
            # 원래 들고 있던 주식 — 시작일 평가액이 원가입니다.
            pre = before[~before["sell"].astype(bool)]
            got_q = got_c = 0.0
            for _, f in pre.iloc[::-1].iterrows():       # 최근 매수부터
                take = min(float(f["q"]), q0 - got_q)
                if take <= 0:
                    break
                got_q += take
                got_c += take * _fix(code, float(f["p"]), f["d"])
            legacy = max(0.0, q0 - got_q)
            qty, cost = q0, got_c + legacy * p0
            if legacy > 1e-9:
                src = "시작일 평가액" if got_q <= 1e-9 else "원장+시작일"

        # 퀀트가 처음 산 날(주문 기준일) 앞은 '기존', 그날부터는 '퀀트'입니다
        # — 수익률(sleeve_positions)과 같은 경계. 그날 들고 있던 주식은
        # 그날 종가에 넘겨받은 것으로 보고, 그때까지의 등락은 기존 몫입니다.
        # (2026-12-08 실측: 에스텍 38주를 10/23에 정리하고 11/13에 퀀트가
        # 새로 샀는데, 10월 매도 손익이 퀀트로 잡혔습니다.)
        e = entries.get(code)
        side = "퀀트" if (e is not None and (s0 is None or e <= s0)) else "기존"
        acc = {s: {"실현": 0.0, "평가": 0.0, "매도": 0.0, "거래": False,
                   "미상": 0.0}
               for s in ("기존", "퀀트")}

        def _handover(day):
            nonlocal cost
            if qty > 0:
                c_e = _close(code, day)
                if c_e:
                    acc["기존"]["평가"] += c_e * qty - cost
                    acc["기존"]["거래"] = True
                    cost = c_e * qty

        unk_q = unk_amt = 0.0
        lastfill = None      # 직전 보유목록 뒤 마지막 체결 {sell, fp, n, avg}
        # 같은 날은 체결 먼저, 그다음 보유목록 (보유목록은 그날 거래 뒤 모습)
        events = [(pd.Timestamp(f["d"]), 0, f) for _, f in after.iterrows()]
        events += [(d_, 1, qd.get(code, 0.0)) for d_, qd in snaps.items()]
        events.sort(key=lambda x: (x[0], x[1]))
        for day, kind_, ev in events:
            if side == "기존" and e is not None and day >= e:
                _handover(e)
                side = "퀀트"
            if kind_ == 1:                               # 보유목록 맞춤
                target = ev
                if not np.isfinite(target):
                    continue                             # 수량 칸이 없던 날
                gap = target - qty
                lf, lastfill = lastfill, None
                if abs(gap) < 1e-6:
                    continue
                px_d = _close(code, day)
                if lf is None and not px_d:
                    continue
                q_before, rest, how, unit = qty, gap, "그날 종가", px_d
                if lf is not None:
                    unit, how = lf["fp"], "체결 수량 정정"
                    if not lf["sell"] and rest > 0:          # 더 샀음
                        cost += rest * lf["fp"]
                        qty += rest
                        rest = 0.0
                    elif not lf["sell"]:                     # 덜 샀음 → 그 매수 되돌림
                        u = min(-rest, lf["n"], qty)
                        cost -= u * lf["fp"]
                        qty -= u
                        rest += u
                    elif rest < 0:                           # 더 팔았음
                        u = min(-rest, qty)
                        avg = cost / qty if qty > 0 else lf["fp"]
                        acc[side]["실현"] += (lf["fp"] - avg) * u
                        acc[side]["매도"] += lf["fp"] * u
                        cost -= avg * u
                        qty -= u
                        rest += u
                    else:                                    # 덜 팔았음 → 그 매도 되돌림
                        u = min(rest, lf["n"])
                        acc[side]["실현"] -= (lf["fp"] - lf["avg"]) * u
                        acc[side]["매도"] -= lf["fp"] * u
                        cost += lf["avg"] * u
                        qty += u
                        rest -= u
                if abs(rest) > 1e-9:                         # 남은 차이는 그날 종가로
                    if not px_d:
                        continue
                    if rest > 0:
                        cost += rest * px_d
                    else:
                        n_ = -rest
                        avg = cost / qty if qty > 0 else px_d
                        acc[side]["실현"] += (px_d - avg) * n_
                        acc[side]["매도"] += px_d * n_
                        cost -= avg * n_
                    if how != "그날 종가":
                        how = "체결 수량 정정 + 그날 종가"
                acc[side]["거래"] = True
                out["보유맞춤"].append({"종목코드": code, "종목명": names.get(code, ""),
                                     "구분": side, "날짜": day,
                                     "원장수량": q_before, "보유수량": target,
                                     "차이": gap, "단가": unit, "근거": how})
                qty = target
                if qty < 1e-9:
                    qty, cost = 0.0, 0.0
                continue
            f = ev
            n_, fp = float(f["q"]), _fix(code, float(f["p"]), f["d"])
            if f["sell"]:
                avail = min(n_, qty)
                if avail > 0:
                    avg = cost / qty
                    acc[side]["실현"] += (fp - avg) * avail
                    acc[side]["매도"] += fp * avail
                    acc[side]["거래"] = True
                    cost -= avg * avail
                    qty -= avail
                    lastfill = {"sell": True, "fp": fp, "n": avail, "avg": avg}
                if n_ - avail > 1e-9:
                    unk_q += n_ - avail
                    unk_amt += fp * (n_ - avail)
                    acc[side]["미상"] += fp * (n_ - avail)
            else:
                qty += n_
                cost += fp * n_
                acc[side]["거래"] = True
                lastfill = {"sell": False, "fp": fp, "n": n_, "avg": np.nan}
            if qty < 1e-9:
                qty, cost = 0.0, 0.0
        if side == "기존" and e is not None:
            _handover(e)
            side = "퀀트"
        if unk_q > 0:
            out["원가미상_매도종목"] += 1
            out["원가미상_매도금액"] += unk_amt
            for s_ in ("기존", "퀀트"):
                if acc[s_]["미상"] > 0:
                    out["원가미상"][s_][0] += 1
                    out["원가미상"][s_][1] += acc[s_]["미상"]

        cur = last.get(code)
        cur = float(cur) if cur is not None and pd.notna(cur) else float("nan")
        unreal = float("nan")
        if qty > 0:
            if np.isfinite(cur):
                unreal = cur * qty - cost
                acc[side]["평가"] += unreal
            else:
                out["가격없음"] += 1
        for s in ("기존", "퀀트"):
            a = acc[s]
            now = (s == side)
            held = now and qty > 0
            if not (a["거래"] or held or a["매도"] > 0):
                continue
            if not now and abs(a["실현"]) + abs(a["평가"]) < 1e-9 and a["매도"] <= 0:
                continue
            rows.append({"종목코드": code, "종목명": names.get(code, ""), "구분": s,
                         "상태": "보유" if held else ("넘김" if not now else "정리"),
                         "보유수량": qty if held else 0.0,
                         "평단": cost / qty if held else float("nan"),
                         "현재가": cur,
                         "실현손익": a["실현"] if a["매도"] > 0 else float("nan"),
                         "미실현손익": (unreal if held else
                                    (a["평가"] if not now and a["평가"] else float("nan"))),
                         "손익": a["실현"] + a["평가"], "매도금액": a["매도"],
                         "원가출처": src})
            b = out[s]
            b["실현"] += a["실현"]
            b["평가"] += a["평가"]
            b["종목수"] += 1
    for s in ("퀀트", "기존"):
        b = out[s]
        b["손익"] = b["실현"] + b["평가"]
        for k in ("실현", "평가", "손익", "종목수"):
            out["계좌"][k] += b[k]
    if rows:
        out["종목별"] = (pd.DataFrame(rows)
                        .sort_values("손익", ascending=False)
                        .reset_index(drop=True))
    return out


# ── 규칙 준수 ───────────────────────────────────────────────────────
def rule_check(state: pd.DataFrame, trades: pd.DataFrame, account: str, *,
               sector_map: dict | None = None, n_target: int = 100,
               tranches: int = 4) -> dict:
    """설계대로 돌고 있는지 — 종목 수·섹터 쏠림·등분 균형·회전율.

    수익률보다 이게 먼저입니다. 수익률은 운이 섞이지만, 종목 수가 100에서
    70으로 줄거나 한 섹터가 40%가 된 것은 규칙이 깨진 것이고 백테스트가
    보장한 성질이 사라진 상태입니다.
    """
    out: dict = {}
    base = (pd.to_numeric(state["기준금액"], errors="coerce")
            if len(state) else pd.Series(dtype="float64"))
    pending = int((base == 0).sum())
    held = int(len(state) - pending)
    out["보유종목수"] = held
    out["미매수"] = pending
    out["목표종목수"] = n_target
    out["종목수편차"] = held + pending - n_target

    if len(state) and "등분" in state.columns:
        cnt = state["등분"].value_counts().sort_index()
        out["등분별종목수"] = {int(k): int(v) for k, v in cnt.items()}
        exp = (len(state) / max(1, tranches))
        out["등분최대편차"] = (float((cnt - exp).abs().max() / exp)
                          if exp > 0 else 0.0)

    if sector_map and len(state):
        sec = _code6(state["종목코드"]).map(
            lambda c: sector_map.get(c, "기타"))
        amt = pd.to_numeric(state["기준금액"], errors="coerce").fillna(0.0)
        tot = float(amt.sum())
        if tot > 0:
            w = amt.groupby(sec.to_numpy()).sum() / tot
            out["섹터비중"] = {str(k): float(v)
                            for k, v in w.sort_values(ascending=False).items()}
            out["최대섹터비중"] = float(w.max())

    if not trades.empty:
        t = trades[trades["계좌"].astype(str) == str(account)].copy()
        if len(t):
            t["기준일"] = pd.to_datetime(t["기준일"])
            p = pd.to_numeric(t.get("체결가"), errors="coerce")
            q = pd.to_numeric(t.get("체결수량"), errors="coerce")
            done = p.notna() & q.notna()
            amt = pd.Series(np.where(done, p * q, np.nan), index=t.index)
            per = amt.groupby(t["기준일"]).sum(min_count=1)
            out["주별체결금액"] = {f"{k:%Y-%m-%d}": float(v)
                              for k, v in per.dropna().items()}
            out["체결건수"] = int(done.sum())
            # 초기 몇 주는 체결 파일 날짜가 주문 다음 날이라 주문서와 짝을 못
            # 짓고 '원장밖 체결' 줄로 따로 들어갔습니다. 그 주문 줄은 실제로는
            # 체결됐으니 미체결로 세지 않습니다 (2026-12-20: 148건 중 139건).
            memo = t.get("메모", pd.Series("", index=t.index)).astype(str)
            out_fill = t[done & memo.str.contains("원장밖")]
            sell_ = t["구분"].astype(str).str.contains("|".join(SELL_WORDS), na=False)
            code_ = _code6(t["종목코드"])
            paired = pd.Series(False, index=t.index)
            if len(out_fill):
                of = pd.DataFrame({"c": code_[out_fill.index], "d": out_fill["기준일"],
                                   "s": sell_[out_fill.index]})
                for i in t.index[~done]:
                    m = of[(of["c"] == code_[i]) & (of["s"] == sell_[i])
                           & (of["d"] > t.at[i, "기준일"])
                           & (of["d"] <= t.at[i, "기준일"] + pd.Timedelta(days=7))]
                    paired[i] = len(m) > 0
            out["미체결건수"] = int((~done & ~paired).sum())
            out["미체결_짝맞춤"] = int(paired.sum())
    return out


def turnover(trades: pd.DataFrame, value: pd.Series, account: str) -> pd.Series:
    """주별 회전율 = 그 주 체결금액 ÷ 그 주 시작 평가액.

    백테스트의 회전율과 같은 뜻이어야 비교가 됩니다. 분모를 '약정액'으로
    하면 분할 진입 중 회전율이 실제보다 낮게 보입니다.
    """
    if trades.empty or value.empty:
        return pd.Series(dtype="float64")
    t = trades[trades["계좌"].astype(str) == str(account)].copy()
    if t.empty:
        return pd.Series(dtype="float64")
    p = pd.to_numeric(t.get("체결가"), errors="coerce")
    q = pd.to_numeric(t.get("체결수량"), errors="coerce")
    ok = p.notna() & q.notna()
    if not ok.any():
        return pd.Series(dtype="float64")
    when = pd.to_datetime(t.loc[ok, "체결일"]).dt.normalize()
    amt = (p[ok] * q[ok]).abs()
    per = pd.Series(amt.to_numpy(), index=when.to_numpy()).groupby(level=0).sum()
    v = value.sort_index()
    # ffill만 쓰면 평가액 곡선보다 앞선 체결(첫 주 매수)이 NaN이 되어
    # 회전율이 조용히 사라집니다 — bfill로 첫 평가액을 끌어다 씁니다.
    denom = (v.reindex(v.index.union(per.index))
             .ffill().bfill().reindex(per.index))
    return (per / denom).replace([np.inf, -np.inf], np.nan).dropna()


# ── 백테스트 대비 괴리 ──────────────────────────────────────────────
def backtest_percentile(live_return: float, bt_returns: pd.Series,
                        days: int) -> dict:
    """실제 수익률이 백테스트의 같은 길이 구간 수익률 분포에서 몇 분위인가.

    왜 분위인가: 백테스트는 과거이고 실제는 현재라 같은 기간을 겹쳐 비교할 수
    없습니다. 대신 '백테스트에서 N일 구간 수익률이 이랬는데 지금은 그 중
    어디쯤'을 보면, 한 주 수익률이 -3%인 게 정상 범위인지 규칙이 깨진 건지
    구분됩니다. 중앙값 근처면 정상, 하위 5% 밖이면 들여다볼 일입니다.
    """
    r = pd.to_numeric(bt_returns, errors="coerce").dropna()
    if len(r) < days + 1 or days < 1:
        return {}
    cum = (1 + r).cumprod()
    win = (cum.shift(-days) / cum - 1).dropna()        # 겹치는 N일 구간 전체
    if not len(win):
        return {}
    pct = float((win < live_return).mean())
    return {"구간일수": int(days), "실제수익률": float(live_return),
            "백테스트_중앙값": float(win.median()),
            "백테스트_5분위": float(win.quantile(0.05)),
            "백테스트_95분위": float(win.quantile(0.95)),
            "분위": pct, "표본수": int(len(win)),
            "판정": ("정상 범위" if 0.05 <= pct <= 0.95
                   else ("백테스트 하위 5% 밖 — 확인 필요" if pct < 0.05
                         else "백테스트 상위 5% 밖 — 운이 좋았습니다"))}


# ── 배틀 — 두 계좌 맞대결 ────────────────────────────────────
# 대시보드의 '수익률 배틀' 화면이 쓰는 계산입니다. 화면 코드(app.py)에 두지
# 않는 이유: 여기 있어야 오프라인 점검(tools/test_battle.py)으로 숫자를
# 검증할 수 있고, fresh_perf()의 다시 읽기 덕에 배포 뒤 옛 코드가 남지
# 않습니다. 입력은 모두 twr()['누적'] 같은 **1.0에서 시작하는 누적 배수**
# 입니다 — 평단 기준 수익률과 섞어 넣으면 비교 자체가 거짓이 됩니다.

def head_to_head(a: pd.Series, b: pd.Series, *, eps: float = 1e-9) -> dict:
    """누적 곡선 두 개를 날짜별로 맞대 봅니다 (공통 거래일만).

    돌려주는 것:
      격차      Series — (a - b) × 100, 단위 %p. 양수면 a가 앞섬
      앞선날    {"a": n, "b": n} — 동률인 날은 어느 쪽에도 안 셉니다
      역전      리드가 넘어간 횟수 (동률을 지나간 경우도 한 번)
      연속      {"누구": "a" | "b" | None, "일수": n} — 지금 리드가 며칠째인지
    """
    out = {"격차": pd.Series(dtype="float64"), "앞선날": {"a": 0, "b": 0},
           "역전": 0, "연속": {"누구": None, "일수": 0}}
    if a is None or b is None or len(a) == 0 or len(b) == 0:
        return out
    idx = a.dropna().index.intersection(b.dropna().index).sort_values()
    if len(idx) == 0:
        return out
    gap = (a.reindex(idx) - b.reindex(idx)) * 100.0
    out["격차"] = gap
    side = pd.Series(np.where(gap > eps * 100, 1,
                              np.where(gap < -eps * 100, -1, 0)), index=idx)
    out["앞선날"] = {"a": int((side == 1).sum()), "b": int((side == -1).sum())}
    led = side[side != 0]
    out["역전"] = int((led != led.shift(1)).sum() - 1) if len(led) else 0
    if len(side) and side.iloc[-1] != 0:
        last = side.iloc[-1]
        n = 0
        for v in side.iloc[::-1]:
            if v != last:
                break
            n += 1
        out["연속"] = {"누구": "a" if last == 1 else "b", "일수": n}
    return out


def weekly_rounds(curves: dict, *, accounts: tuple = ("a", "b")) -> pd.DataFrame:
    """주 단위(금요일 마감) 라운드 — 각 곡선의 그 주 수익률과 승자.

    curves: {키: 누적 배수 Series}. accounts에 든 두 키끼리만 승부를 가리고,
    나머지(지수 등)는 참고로 같은 주 수익률만 붙입니다.
    첫 주는 측정 시작일 값(1.0)을 기준으로 잽니다. 마지막 주가 금요일 전에
    끝났으면 '진행중'으로 표시합니다 — 아직 결판나지 않은 라운드입니다.
    """
    ka, kb = accounts
    if ka not in curves or kb not in curves:
        return pd.DataFrame()
    idx = (curves[ka].dropna().index
           .intersection(curves[kb].dropna().index).sort_values())
    if len(idx) < 2:
        return pd.DataFrame()
    cols = {}
    for k, s in curves.items():
        s = s.dropna().sort_index()
        if k not in (ka, kb):
            s = s.reindex(idx).ffill()
        else:
            s = s.reindex(idx)
        if s.dropna().empty:
            continue
        wk = s.resample("W-FRI").last()
        prev = wk.shift(1)
        prev.iloc[0] = s.dropna().iloc[0]
        cols[k] = wk / prev - 1.0
    df = pd.DataFrame(cols)
    df.index.name = "주말"
    starts = pd.Series(idx, index=idx).resample("W-FRI").first()
    ends = pd.Series(idx, index=idx).resample("W-FRI").last()
    df["시작"], df["끝"] = starts, ends
    df = df.dropna(subset=["끝"])
    diff = df[ka] - df[kb]
    df["승자"] = np.where(diff > 1e-12, ka, np.where(diff < -1e-12, kb, ""))
    df["진행중"] = df.index > idx.max()
    return df


def last_day_moves(px: pd.DataFrame, codes=None) -> pd.Series:
    """종목별 최근 거래일 등락률 (그 종목의 마지막 두 종가).

    가장 최근 날짜에 종가가 없는 종목(거래정지·상장폐지)은 뺍니다 — 며칠
    전 등락을 '오늘'로 띄우면 안 됩니다.
    """
    if px is None or px.empty:
        return pd.Series(dtype="float64")
    p = px.sort_index()
    if codes is not None:
        keep = [c for c in _code6(pd.Series(list(codes))) if c in p.columns]
        p = p[keep]
    last_day = p.index.max()
    out = {}
    for c in p.columns:
        s = p[c].dropna()
        if len(s) >= 2 and s.index[-1] == last_day and s.iloc[-2] > 0:
            out[c] = float(s.iloc[-1] / s.iloc[-2] - 1.0)
    return pd.Series(out, dtype="float64")


def pnl_highlights(pnl: pd.DataFrame, n: int = 3) -> dict:
    """보유 종목 중 많이 오른 것·많이 빠진 것.

    원가를 모르는 종목(원가미상)은 수익률이 없으니 순위에서 빠집니다 —
    추정해서 넣으면 1등이 거짓이 될 수 있습니다.
    """
    out = {"효자": pd.DataFrame(), "아픈": pd.DataFrame(),
           "플러스": 0, "계산됨": 0, "보유": 0}
    if pnl is None or pnl.empty or "수익률" not in pnl.columns:
        return out
    known = pnl[pnl["수익률"].notna()]
    out["보유"] = int(len(pnl))
    out["계산됨"] = int(len(known))
    out["플러스"] = int((known["손익"] > 0).sum())
    out["효자"] = (known[known["수익률"] > 0]
                 .sort_values("수익률", ascending=False).head(n))
    out["아픈"] = (known[known["수익률"] < 0]
                 .sort_values("수익률", ascending=True).head(n))
    return out


# ── 종합 — 국장 + 미국장을 원화로 합치기 ─────────────────────
# 두 시장의 수익률을 그냥 평균내면 안 됩니다 — 넣은 돈의 크기가 다르고,
# 미국 주식은 환율로도 벌거나 잃습니다. 그래서 날마다 '원화 총평가액'을
# 만들고, 입출금도 원화로 바꿔 twr()에 그대로 넣습니다.
#
#     V(t) = V_kr(t) + V_us(t) × 환율(t)
#     F(t) = F_kr(t) + F_us(t) × 환율(t)
#
# 거래일이 다른 날(한쪽만 휴장)은 쉬는 시장의 평가액을 전날 값으로 둡니다
# — 실제로 그 시장 가격이 안 움직였으니까요. 환율은 그날도 움직입니다.

def combine_markets(parts: dict, fx: pd.Series | None,
                    fx_markets: tuple = ("us",)) -> pd.DataFrame:
    """시장별 twr() 결과를 원화로 합친 시간가중수익률.

    parts: {"kr": twr 결과(원화), "us": twr 결과(달러), ...} — 비거나 None인
           시장은 건너뜁니다 (그 사람이 그 시장에 없으면 비중 0).
    fx:    날짜 → 1달러당 원화. fx_markets에 든 시장에만 곱합니다.
    돌려주는 것: twr()와 같은 열 + 시장별 원화 평가액 열 ("평가액_kr" 등).
    환율이 필요한데 없으면 빈 표 — 환율 없이 합치면 단위가 섞입니다.
    """
    use = {m: t for m, t in parts.items() if t is not None and len(t)}
    if not use:
        return pd.DataFrame()
    need_fx = [m for m in use if m in fx_markets]
    if need_fx and (fx is None or fx.dropna().empty):
        return pd.DataFrame()
    idx = pd.DatetimeIndex(sorted(set().union(*[t.index for t in use.values()])))
    x = None
    if need_fx:
        f = fx.dropna().sort_index()
        x = f.reindex(f.index.union(idx)).ffill().bfill().reindex(idx)
    vals, flows = {}, pd.Series(0.0, index=idx)
    n_all, has_n = pd.Series(0.0, index=idx), False
    for m, t in use.items():
        if "종목수" in t.columns:            # 두 시장 종목 수를 더해 둡니다
            has_n = True
            n_all = n_all + (pd.to_numeric(t["종목수"], errors="coerce")
                             .reindex(idx).ffill().fillna(0.0))
        v = t["평가액"].reindex(idx).ffill().fillna(0.0)
        fl = t["순입출금"].reindex(idx).fillna(0.0)
        # 그 시장이 처음 잡히는 날은 그날 평가액 전체를 '들어온 돈'으로 봅니다
        # — twr()가 첫날 수익을 0으로 두는 것과 같은 약속입니다.
        # 왜 (2026-11-22 실측): 미국 첫 보유(10/16)는 보유목록만 올라오고
        # 체결내역이 없어 입금이 0이었습니다. 미국 탭 혼자는 첫날을 기준점으로
        # 삼으니 괜찮았지만, 합산에서는 미국 주식 전체가 하루 수익으로 잡혀
        # 두 시장 다 마이너스인데 종합이 +67% / +86%로 나왔습니다.
        t0 = t["평가액"].dropna().index.min()
        fl.loc[t0] = v.loc[t0]
        if m in fx_markets:
            v, fl = v * x, fl * x
        vals[f"평가액_{m}"] = v
        flows = flows + fl
    V = pd.DataFrame(vals).sum(axis=1)
    live = V[V > 0]
    if live.empty:
        return pd.DataFrame()
    start = live.index[0]
    out = twr(V.loc[start:], flows.loc[start:])
    for k, v in vals.items():
        out[k] = v.loc[start:]
    if x is not None:
        out["환율"] = x.loc[start:]
    # 합산 곡선도 신뢰 점검이 바구니 크기를 보게 합니다 (twr_trust 참고).
    # 빠뜨리면 시장별로는 통과한 초기 몇 종목짜리 구간이 합산에서만 8%
    # 하나로 판정돼 '설명 안 되는 변화'로 숨겨집니다 (2026-11-28 실측).
    if has_n:
        out["종목수"] = n_all.loc[start:].astype(int)
    return out


def blended_bench(comb: pd.DataFrame, benches: dict, fx: pd.Series | None = None,
                  fx_markets: tuple = ("us",)) -> pd.Series:
    """'같은 비중 지수' — 그 사람의 시장 비중대로 각 시장 지수를 샀다면.

    comb:    combine_markets() 결과 (평가액_<시장> 열로 전날 비중을 씁니다)
    benches: {"kr": 지수 누적 배수, "us": SPY 누적 배수(달러)}
    하루 수익률 = Σ 전날비중_m × 지수수익률_m (미국 지수는 원화로 환산).
    비중이 0인 시장(아직 안 산 시장)은 그날 영향이 없습니다.
    돌려주는 것: 누적 배수 Series (comb와 같은 날짜, 1.0에서 시작).
    """
    if comb is None or comb.empty:
        return pd.Series(dtype="float64")
    idx = comb.index
    cols = [c for c in comb.columns if c.startswith("평가액_")]
    total = comb[cols].sum(axis=1)
    r = pd.Series(0.0, index=idx)
    for c in cols:
        m = c.split("_", 1)[1]
        b = benches.get(m)
        if b is None or b.dropna().empty:
            continue
        b = b.dropna().sort_index()
        lvl = b.reindex(b.index.union(idx)).ffill().reindex(idx)
        if m in fx_markets and "환율" in comb.columns:
            lvl = lvl * comb["환율"]
        rm = (lvl / lvl.shift(1) - 1.0).fillna(0.0)
        w = (comb[c] / total).shift(1).fillna(0.0)
        r = r + w * rm
    r.iloc[0] = 0.0
    return (1 + r.replace([np.inf, -np.inf], 0.0).fillna(0.0)).cumprod()
