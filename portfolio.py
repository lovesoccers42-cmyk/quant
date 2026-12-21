# -*- coding: utf-8 -*-
"""실전 분할 리밸런싱 — 이번 주에 뭘 사고 팔지 계산합니다.

왜 필요한가
-----------
백테스트에서 한국장 최적 설정은 '100종목 · 주간 · 4등분'이었습니다.
매주 리밸런싱하되 자금의 1/4만 손대는 방식입니다. 간격은 짧아지는데
회전율은 월간과 같아서(연 211% vs 212%) 증권거래세가 늘지 않습니다.

그런데 모델은 매번 '지금 좋은 100종목' 명단만 내놓습니다. 그걸 그대로
따르면 매주 포트폴리오 전체를 갈아엎게 되고, 그건 백테스트에서 연 634%
회전율로 초과수익 -12%p를 낸 바로 그 방식입니다.

그래서 보유 상태를 기억했다가, 매주 **한 등분만** 손봅니다.

어느 등분을 손볼지는 ISO 주차 % 등분수로 정합니다. 실행을 한 주 건너뛰어도
순서가 꼬이지 않고, 같은 주에 두 번 돌려도 같은 등분을 봅니다.
"""
from __future__ import annotations

import csv
import json
import logging
import re
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

import config
import store

log = logging.getLogger("quant_agent.portfolio")

# 보유 상태는 프로필마다 다른 테이블에 들어갑니다. 섞이면 한 사람의 매도가
# 다른 사람 주문서에 나타납니다. 그래서 테이블 이름을 인자로 받고, 기본값은
# 두지 않습니다 — 실수로 main 테이블에 alt를 쓰는 일을 막습니다.
STATE = "kor_portfolio"     # main 프로필 (기존 이름 유지)

# ── 시장 전환 ────────────────────────────────────────────────
# 이 모듈은 원래 한국 전용이었습니다. 종목코드를 "앞자리 0을 살린 6자리
# 숫자"로 다루는 곳이 아홉 군데 있는데, 거기에 'AAPL'이 들어가면
#   · zfill(6)  → '00AAPL'
#   · \D 제거   → ''  (종목이 통째로 사라집니다)
# 이 됩니다. 인자로 넘기면 아홉 군데 중 하나만 빠뜨려도 조용히 망가지므로
# 프로세스 단위 스위치로 둡니다. 러너는 한 번에 한 시장만 다룹니다.
#
# 한국 경로는 MARKET이 "kr"로 남아 있는 한 동작이 한 글자도 달라지지
# 않습니다. 실제 돈이 들어 있는 쪽이라 그게 조건입니다.
MARKET = "kr"


def set_market(market: str) -> None:
    """이 프로세스가 다룰 시장을 정합니다 ('kr' 또는 'us'). 러너 맨 위에서."""
    global MARKET
    m = str(market).lower()
    if m not in ("kr", "us"):
        raise ValueError(f"시장은 'kr' 또는 'us'만 됩니다: {market!r}")
    MARKET = m


def _code(x) -> str:
    """종목코드 정규화 — 한국은 6자리 0채움, 미국은 대문자 티커."""
    s = str(x).strip()
    if MARKET == "us":
        return s.upper()
    return re.sub(r"\D", "", s).zfill(6)


def _code_ok(s: pd.Series) -> pd.Series:
    """정규화된 코드가 쓸 만한지."""
    if MARKET == "us":
        return s.str.len().between(1, 10) & s.str.match(r"^[A-Z0-9.\-]+$")
    return (s.str.len() == 6) & (s != "000000")


def _hold_log() -> str:
    """재동기화 기록 테이블 — 시장마다 다릅니다.

    예전에는 모듈 상수 `HOLDINGS_LOG = "kor_holdings_log"` 하나였습니다.
    그러면 **미국 재동기화가 달러 평가액을 한국 기록에 씁니다.** 이 테이블이
    대시보드의 평가액 곡선과 시간가중수익률의 원천이라, 섞이는 순간 한국
    성과가 통째로 망가집니다 (되돌릴 방법도 없습니다).
    """
    return "us_holdings_log" if MARKET == "us" else "kor_holdings_log"


def _write(table: str, df):
    """store.write — 시장 가드를 반드시 통과시킵니다."""
    return store.write(_guard(table), df)


def _upsert(table: str, df):
    """store.upsert — 시장 가드를 반드시 통과시킵니다."""
    return store.upsert(_guard(table), df)


def _guard(table: str) -> str:
    """미국 러너가 한국 테이블에 쓰는 사고를 막습니다 (반대도)."""
    t = str(table)
    if MARKET == "us" and t.startswith("kor_"):
        raise ValueError(
            f"시장이 'us'인데 한국 테이블 {t!r}에 쓰려고 합니다. "
            f"러너가 table= 인자를 빠뜨렸습니다.")
    if MARKET == "kr" and t.startswith("us_"):
        raise ValueError(
            f"시장이 'kr'인데 미국 테이블 {t!r}에 쓰려고 합니다.")
    return t

# 무매매 밴드 — 목표 금액에서 이 비율 안으로 벗어난 건 되돌리지 않습니다.
# 백테스트(config.REBAL_BAND)와 같은 값이어야 합니다. 비중 조절과 현금 투입이
# 같은 숫자를 써야 "밴드 안은 손대지 않는다"는 규칙이 한 가지로 유지됩니다.
BAND = 0.20


def _sizes(n: int, tranches: int) -> list[int]:
    return [n // tranches + (1 if j < n % tranches else 0) for j in range(tranches)]


# 보유 종목 목록을 사람이 붙여넣은 그대로 받아들이기 위한 준비 ───────────
#
# 증권사 화면이나 엑셀에서 긁어 붙이면 세 가지가 어긋납니다.
#   1. 구분자가 쉼표가 아니라 탭입니다 (엑셀 복사의 기본)
#   2. GitHub Actions 입력창은 줄바꿈을 보존하지 않습니다 — 100줄이 한 줄로
#      뭉쳐서 들어옵니다
#   3. 엑셀이 종목코드의 앞자리 0을 지웁니다 (005930 → 5930, 000070 → 70)
# 이걸 전부 사람에게 고치라고 하는 대신 코드가 받아들입니다.

_HEADER_WORDS = ("종목코드", "코드", "티커", "종목", "평가금액", "금액", "평가",
                 "종목명", "이름", "name", "code", "ticker",
                 "수량", "주식수", "잔고", "qty")

# 줄바꿈이 사라진 한 줄에서 레코드 경계를 찾습니다. 이름 뒤의 공백 다음에
# '숫자 + 구분자'가 오면 거기가 다음 종목의 시작입니다.
_RECORD_SPLIT = re.compile(r" +(?=\d{1,6}[\t,;|])")


def _to_number(v) -> float:
    """'1,234,500원' 같은 값도 숫자로. 못 읽으면 0."""
    if isinstance(v, (int, float)):
        return float(v) if pd.notna(v) else 0.0
    s = re.sub(r"[^\d.\-]", "", str(v))
    try:
        return float(s) if s not in ("", "-", ".") else 0.0
    except ValueError:
        return 0.0


# 증권사 보유 화면에는 예수금(현금) 줄이 섞여 있습니다. 그걸 종목으로 읽으면
# '예수금'이라는 종목을 들고 있는 것처럼 되고(코드 자릿수를 맞추느라 숫자가
# 종목코드로 둔갑합니다), 현금은 어디에도 안 잡힙니다. 그래서 **종목코드를
# 정규화하기 전에** 줄 단위로 떼어냅니다 — 보유 화면을 그대로 내려받아
# 올려도 되게.
_CASH_WORDS = ("현금", "예수금", "예수", "cash", "d+2", "증거금",
               "주문가능", "미수")
_CASH_SPLIT = re.compile(r"\s+(?=(?:예수금|예수|현금|증거금|주문가능|미수|"
                         r"[Dd]\s*\+\s*2|[Cc][Aa][Ss][Hh]))")


def extract_cash(src) -> tuple:
    """보유 목록에서 예수금·현금 줄을 떼어내 (나머지, 현금)으로 돌려줍니다.

    판정: 줄에 현금을 뜻하는 낱말이 있고, **첫 칸이 6자리 숫자(종목코드)가
    아니면** 현금 줄입니다. 금액은 그 줄의 숫자 중 가장 큰 값으로 봅니다
    ('D+2예수금,123456' 처럼 숫자가 하나뿐인 경우도, 여러 칸이 있는 경우도
    같은 규칙으로 잡힙니다).
    """
    if isinstance(src, pd.DataFrame) or isinstance(src, (list, tuple)):
        df = src.copy() if isinstance(src, pd.DataFrame) else pd.DataFrame(list(src))
        if df.empty or "종목코드" not in df.columns:
            return src, 0.0
        code = df["종목코드"].astype(str).str.strip()
        name = df.get("종목명", pd.Series("", index=df.index)).astype(str)
        blob = (code + " " + name).str.lower()
        is_cash = blob.apply(lambda t: any(w in t for w in _CASH_WORDS))
        is_cash &= ~code.str.fullmatch(r"\d{6}").fillna(False)
        if not is_cash.any():
            return src, 0.0
        cash = float(pd.to_numeric(df.loc[is_cash, "평가금액"],
                                   errors="coerce").fillna(0).sum())
        return df[~is_cash].copy(), cash

    text = str(src)
    if len(text) < 4096 and "\n" not in text and "\t" not in text:
        try:
            pp = Path(text)
            if pp.exists():
                text = pp.read_text(encoding="utf-8-sig")
        except (OSError, ValueError):
            pass
    lines = [ln for ln in text.replace("\r\n", "\n").split("\n") if ln.strip()]
    if len(lines) <= 1:
        # 줄바꿈이 사라진 붙여넣기 — 레코드 경계를 되살립니다. 기본 규칙은
        # '공백 뒤에 숫자+구분자'인데, 예수금 줄은 숫자로 시작하지 않아 앞
        # 종목에 붙어버립니다(그러면 현금이 조용히 사라집니다). 그래서 현금
        # 낱말 앞에서도 끊습니다.
        rough = _RECORD_SPLIT.split(text.strip())
        lines = []
        for part in rough:
            lines.extend(x for x in _CASH_SPLIT.split(part) if x.strip())

    keep, cash = [], 0.0
    for ln in lines:
        low = ln.lower()
        first = re.split(r"[\t,;|]", ln)[0].strip().strip('"')
        if (any(w in low for w in _CASH_WORDS)
                and not re.fullmatch(r"\d{6}", first)):
            nums = [_to_number(x) for x in re.findall(r"[\d,]+(?:\.\d+)?", ln)]
            nums = [n for n in nums if n > 0]
            if nums:
                cash += max(nums)
                continue
        keep.append(ln)
    return "\n".join(keep), cash


def parse_holdings(src) -> pd.DataFrame:
    """보유 종목 목록을 어떤 모양으로 받아도 종목코드·평가금액·종목명으로.

    받아들이는 것: DataFrame, 레코드 리스트, CSV/TSV 파일 경로, 그리고
    엑셀에서 복사해 붙여넣은 문자열(탭 구분, 줄바꿈이 없어도 됨).
    """
    if isinstance(src, pd.DataFrame):
        df = src.copy()
    elif isinstance(src, (list, tuple)):
        df = pd.DataFrame(list(src))
    else:
        text = str(src)
        # 파일 경로로 들어왔으면 읽어 옵니다. 붙여넣은 내용이 그대로 들어올
        # 수도 있으므로, 경로로 해석할 수 없는 문자열은 조용히 넘깁니다
        # (윈도에서는 Path()가 특수문자에 예외를 던집니다).
        if len(text) < 4096 and "\n" not in text and "\t" not in text:
            try:
                p = Path(text)
                if p.exists():
                    text = p.read_text(encoding="utf-8-sig")
            except (OSError, ValueError):
                pass

        lines = [ln for ln in text.replace("\r\n", "\n").split("\n") if ln.strip()]
        if len(lines) <= 1:
            # 줄바꿈이 사라진 경우 — 레코드 경계를 되살립니다
            lines = [ln for ln in _RECORD_SPLIT.split(text.strip()) if ln.strip()]

        if "\t" in lines[0]:
            # csv 모듈을 씁니다 — "6,267,500원" 처럼 따옴표 안에 구분자가
            # 들어 있는 칸을 직접 split으로 자르면 숫자가 쪼개집니다.
            parts = list(csv.reader(lines, delimiter="\t"))
        elif "," in lines[0]:
            parts = list(csv.reader(lines))
        else:
            parts = [re.split(r"\s+", ln.strip()) for ln in lines]
        parts = [[c.strip() for c in row] for row in parts if any(c.strip() for c in row)]

        first = parts[0]
        has_header = any(any(w in c.lower() for w in _HEADER_WORDS) for c in first)
        body = parts[1:] if has_header else parts

        cols = ["종목코드", "평가금액", "종목명"]
        if has_header:
            # 헤더가 있으면 순서가 달라도 맞춰 줍니다
            idx = {}
            for i, c in enumerate(first):
                lc = c.lower()
                if any(w in lc for w in ("종목코드", "코드", "티커", "code", "ticker")):
                    idx.setdefault("종목코드", i)
                elif any(w in lc for w in ("평가금액", "금액", "평가")):
                    idx.setdefault("평가금액", i)
                elif any(w in lc for w in ("종목명", "이름", "name")):
                    idx.setdefault("종목명", i)
                elif any(w in lc for w in ("수량", "주식수", "잔고", "qty")):
                    # 수량은 주문 계산에 쓰지 않습니다(금액으로 돕니다).
                    # 일별 평가액·정확한 주식수 복원을 위해 받아 둡니다.
                    idx.setdefault("수량", i)
            if "종목코드" in idx and "평가금액" in idx:
                rows = [{k: (r[i] if i < len(r) else "") for k, i in idx.items()}
                        for r in body]
                df = pd.DataFrame(rows)
            else:
                df = pd.DataFrame(body).iloc[:, :3]
                df.columns = cols[:df.shape[1]]
        else:
            df = pd.DataFrame(body).iloc[:, :3]
            df.columns = cols[:df.shape[1]]

    df = df.rename(columns={c: str(c).strip() for c in df.columns})
    if "종목코드" not in df.columns or "평가금액" not in df.columns:
        raise ValueError(
            "'종목코드'와 '평가금액'을 찾지 못했습니다. "
            f"읽어낸 컬럼: {list(df.columns)}. "
            "엑셀에서 '종목코드 / 평가금액 / 종목명' 세 칸을 복사해 붙여넣으세요.")

    # 엑셀이 지워버린 앞자리 0을 되살립니다 (70 → 000070).
    # 미국은 티커라 숫자 추출을 하면 안 됩니다 — _code가 갈라 줍니다.
    df["종목코드"] = df["종목코드"].map(_code)
    df["평가금액"] = df["평가금액"].map(_to_number)
    if "종목명" not in df.columns:
        df["종목명"] = ""
    df["종목명"] = df["종목명"].fillna("").astype(str).str.strip()

    # 수량은 있으면 받고 없으면 비웁니다 — 주문 계산은 금액으로만 합니다.
    if "수량" in df.columns:
        df["수량"] = pd.to_numeric(
            df["수량"].astype(str).str.replace(r"[^\d.\-]", "", regex=True),
            errors="coerce")
    else:
        df["수량"] = np.nan

    df = df[_code_ok(df["종목코드"])]
    df = df[df["평가금액"] > 0].drop_duplicates("종목코드")
    return df[["종목코드", "평가금액", "종목명", "수량"]].reset_index(drop=True)


def seed(holdings, *, tranches: int = 4, today: date | None = None,
         table: str = STATE) -> dict:
    """이미 들고 있는 종목을 등분에 나눠 넣습니다 — 전환의 출발점.

    이걸 안 하면 첫 주문서가 '100종목 신규 매수'로 나옵니다. 이미 주식을
    들고 있는데 살 돈이 없으니 실행이 불가능하고, 한 주에 전 재산을 다
    갈아엎는 것도 진입 시점을 하루에 몰아버리는 일입니다.

    등분은 **종목 수가 아니라 금액**이 비슷해지게 나눕니다. 매주 한 등분을
    팔아 그 돈으로 새 종목을 사기 때문에, 금액이 쏠려 있으면 어떤 주에는
    살 돈이 모자라고 어떤 주에는 남습니다.

    holdings: parse_holdings가 받아들이는 모든 형태 — DataFrame, 레코드 리스트,
              CSV/TSV 경로, 엑셀에서 복사한 문자열.
    """
    today = today or date.today()
    tranches = max(1, int(tranches))

    df = parse_holdings(holdings)
    if df.empty:
        raise ValueError(
            "읽어낼 보유 종목이 없습니다. 종목코드가 6자리 숫자이고 "
            "평가금액이 0보다 큰 줄이 하나도 없습니다.")

    # 큰 종목부터 '지금 가장 가벼운 등분'에 넣습니다. 금액 균형을 맞추는
    # 가장 단순한 방법이고, 종목 수가 적을 때도 최선에 가깝게 나뉩니다.
    df = df.sort_values("평가금액", ascending=False)
    totals = [0.0] * tranches
    rows = []
    for _, r in df.iterrows():
        j = int(min(range(tranches), key=lambda k: totals[k]))
        totals[j] += float(r["평가금액"])
        rows.append({"종목코드": r["종목코드"], "등분": j, "편입일": today,
                     "기준금액": float(r["평가금액"]),
                     "종목명": str(r.get("종목명", "") or ""), "섹터": ""})

    state = pd.DataFrame(rows)
    state["편입일"] = pd.to_datetime(state["편입일"])
    _write(table, state)

    total = float(df["평가금액"].sum())
    share = [round(v / total, 4) if total else 0.0 for v in totals]
    log.info("보유 %d종목을 %d등분에 배분 — 등분별 금액비중 %s",
             len(state), tranches, share)
    return {"보유종목수": len(state), "등분수": tranches, "총평가액": total,
            "등분별금액": [round(v) for v in totals], "등분별비중": share,
            # 금액이 고르지 않으면 어떤 주에는 살 돈이 모자랍니다.
            "금액균형경고": (None if len(df) >= tranches * 2 and max(share) <= 0.40
                        else f"등분별 금액이 고르지 않습니다(최대 {max(share):.0%}). "
                             f"보유 종목이 {len(df)}개뿐이라 한 주에 팔 돈과 살 돈이 "
                             f"어긋날 수 있습니다 — 모자라면 그 주는 살 수 있는 "
                             f"만큼만 사고 다음 차례에 채우세요.")}



def _lot_fit(out: dict, keep: list, price_map, capital: float,
             tol: float) -> dict:
    """비싼 종목도 '1주'는 담도록 목표 금액을 손봅니다.

    왜 필요한가: 한국 주식은 1주 단위라 목표 금액보다 주가가 비싸면 아예 못
    삽니다. 1000만원·100종목이면 종목당 10만원이라 **상위 100종목 중 평균
    9종목**이 그렇게 빠집니다. 빠진 자리는 다음 순위로 채우는데, 그러면
    '비싼 주식은 안 사는' 전략이 됩니다 — 백테스트에는 없던 제약입니다.
    2024~2025 7개 시점 실측: 그렇게 채운 포트폴리오는 제약 없는 포트폴리오보다
    12개월 수익률이 평균 4.26%p 낮았고 7개 시점 모두 낮았습니다.

    그래서 목표의 tol배까지는 '1주 값'을 목표로 바꿔 한 주만 담고, 나머지
    종목의 목표를 비례로 줄여 총액을 맞춥니다. tol=2로 실측하면 제약 없는
    포트폴리오와의 차이가 +0.67%p(표준편차 4.16%p) — 사실상 같아집니다.
    tol=3은 +4.85%p였지만 비싼 9종목에 전체의 15~20%가 실립니다. 그건
    '비싼 주식에 베팅'이라 2배로 멈춥니다.
    """
    if not price_map or tol <= 1 or capital <= 0:
        return out
    cur = dict(out)
    for _ in range(3):
        fixed, rest = {}, []
        for c in keep:
            px, amt = price_map.get(c), cur.get(c, 0.0)
            if (px is None or not np.isfinite(px) or px <= 0 or amt <= 0
                    or px <= amt):
                rest.append(c)
                continue
            if px <= amt * tol:
                fixed[c] = float(px)      # 1주만
            else:
                rest.append(c)            # 2배를 넘으면 포기 (다음 순위로)
        if not fixed:
            return cur
        rem = float(capital) - sum(fixed.values())
        base = sum(cur.get(c, 0.0) for c in rest)
        if rem <= 0 or base <= 0:
            return out                    # 비싼 종목이 너무 많으면 손대지 않음
        nxt = dict(fixed)
        for c in rest:
            nxt[c] = cur.get(c, 0.0) * rem / base
        if all(abs(nxt[c] - cur.get(c, 0.0)) < 1.0 for c in keep):
            return nxt
        cur = nxt
    return cur


def target_amounts(ranked, *, capital: float, n: int, weighting: str = "equal",
                   price_map=None, vol_map=None, cap: float = 0.0,
                   rank_map=None, universe_n: int = 0,
                   lot_tol: float = 0.0) -> dict:
    """종목별 목표 금액. 백테스트의 비중 방식을 실전 주문서에 그대로 옮깁니다.

    이게 없으면 주문서는 전 종목에 같은 금액을 배정합니다 — 그러면 점수가중을
    검증해 놓고 실제로는 동일가중을 사게 됩니다. 백테스트에서 그 둘의 차이가
    9.5년 누적 +12.75%p였습니다.

    ranked는 점수 좋은 순 전체 명단입니다(버퍼 구간 포함). 순위는 그 전체에서
    매깁니다 — 상위 n위 안에서만 매기면 버퍼 구간 종목이 꼴찌 비중을 받고
    n위 안에 들어오는 순간 비중이 튑니다.
    """
    codes = [_code(c) for c in ranked]
    if not codes or capital <= 0:
        return {}
    w = {}
    if weighting == "score":
        # 전체 유니버스 순위가 있으면 그걸 씁니다 (백테스트와 동일).
        # 없으면 받은 명단 안에서의 순서로 물러섭니다.
        if rank_map and universe_n > 0:
            m = float(universe_n)
            for c in codes:
                rk = rank_map.get(c)
                rk = float(rk) if rk is not None and np.isfinite(rk) else m
                w[c] = max(m - rk + 1.0, 1.0)
        else:
            m = len(codes)
            for i, c in enumerate(codes):
                w[c] = float(m - i)
    elif weighting == "invvol":
        vol = vol_map or {}
        vals = [v for v in (vol.get(c) for c in codes)
                if v is not None and np.isfinite(v) and v > 0]
        if len(vals) < max(5, len(codes) // 2):
            w = {c: 1.0 for c in codes}          # 데이터가 모자라면 동일가중
        else:
            med = float(np.median(vals))
            for c in codes:
                v = vol.get(c)
                v = float(v) if (v is not None and np.isfinite(v) and v > 0) else med
                w[c] = 1.0 / v
    else:
        w = {c: 1.0 for c in codes}

    # 상한 적용 후 상위 n종목에 배분
    keep = codes[:n]
    sub = np.array([w[c] for c in keep], dtype="float64")
    sub = sub / sub.sum()
    if 0 < cap < 1 and len(keep) * cap >= 1:
        for _ in range(100):
            over = sub > cap + 1e-12
            if not over.any():
                break
            excess = float((sub[over] - cap).sum())
            sub[over] = cap
            free = ~over
            base_ = float(sub[free].sum())
            if base_ <= 0:
                sub[free] += excess / max(int(free.sum()), 1)
                break
            sub[free] += excess * (sub[free] / base_)
        sub = sub / sub.sum()

    out = {c: float(capital) * float(x) for c, x in zip(keep, sub)}
    # 1주 제약 보정 — 비싼 종목도 한 주는 담고 나머지를 비례로 줄입니다.
    out = _lot_fit(out, keep, price_map, capital, float(lot_tol or 0.0))
    # 버퍼 구간 종목도 목표가 있어야 비중 조절을 계산할 수 있습니다.
    # 순위 밖이니 n위 종목의 목표를 그대로 씁니다 (더 싣지는 않음).
    tail = float(min(out.values())) if out else 0.0
    for c in codes[n:]:
        out.setdefault(c, tail)
    return out


def _affordable(codes, price_map, amount_of):
    """1주 가격이 그 종목의 목표 금액보다 비싸면 걸러냅니다 (한국 주식은 1주 단위).

    amount_of는 종목코드 → 목표 금액 함수입니다. 비중 방식에 따라 종목마다
    목표가 다르므로 하나의 '종목당 배정액'으로는 판정할 수 없습니다.
    """
    if price_map is None:
        return list(codes), []
    ok, over = [], []
    for c in codes:
        px, amt = price_map.get(c), amount_of(c)
        if px is None or not np.isfinite(px) or px <= 0 or not amt or amt <= 0:
            ok.append(c)          # 주가나 목표를 모르면 통과 (수량 칸은 비움)
        elif float(px) <= float(amt):
            ok.append(c)
        else:
            over.append(c)
    return ok, over


def load_state(table: str = STATE) -> pd.DataFrame:
    table = _guard(table)
    cols = ["종목코드", "등분", "편입일", "기준금액", "종목명", "섹터"]
    df = store.read(table)
    if df.empty:
        return pd.DataFrame(columns=cols)
    df["종목코드"] = df["종목코드"].map(_code)
    # 기준금액은 나중에 추가된 컬럼입니다 — 예전 파일에는 없습니다.
    if "기준금액" not in df.columns:
        df["기준금액"] = np.nan
    return df


def current_slot(tranches: int, today: date | None = None,
                 offset: int = 0) -> int:
    """이번에 손볼 등분 번호. ISO 주차 기준이라 한 주 걸러도 안 꼬입니다.

    offset은 프로필마다 손보는 등분을 엇갈리게 합니다. 두 계좌가 같은 주에
    같은 소형주를 동시에 사면 서로 호가를 밀어올리기 때문입니다.
    """
    today = today or date.today()
    tr = max(1, tranches)
    return (int(today.isocalendar()[1]) + int(offset)) % tr


# ── 초기 진입 분할 ───────────────────────────────────────────
# tranches 하나가 두 가지를 같이 정합니다: 한 종목을 얼마나 자주 점검하는지
# (리밸런싱 주기)와, 처음 100종목을 몇 번에 나눠 담는지(진입 분할). 한국은
# 주 1회 x 4등분이라 둘이 같은 값이어도 맞습니다 — 4주마다 한 바퀴.
#
# 미국은 월 1회 전체 점검(1등분)이 검증된 리듬입니다. 그런데 그러면 첫 달에
# 100종목을 하루에 담습니다 — 전 재산이 그 하루의 주가에 걸립니다. 진입만
# 쪼개고 다 채운 뒤에 원래 주기로 돌아가는 것이 이 두 함수입니다.
def entry_stage(table: str = STATE, *, entry_tranches: int = 4,
                tranches: int = 1, n: int = 0) -> dict:
    """이번 회차의 등분 수와 신규 매수 상한을 정합니다.

    단계
      첫진입  상태가 비어 있음
      진입중  미매수가 남았거나 목표 n종목을 아직 못 채웠음
      운용    다 채웠음 — 상한 없음

    **진입 중에도 등분 수는 운용값(미국 1)을 그대로 씁니다.** 그래야 매달
    전체 보유가 점검됩니다 — 순위 버퍼 밖으로 밀려난 종목은 그 달에
    팔리고, 목표 비중에서 ±20% 넘게 벗어난 종목은 그 달에 조절됩니다.
    진입에서 나누는 것은 **신규 매수뿐**입니다(최대매수).

    등분을 쪼개서 나누는 방법도 되지만 그러면 진입 기간 동안 한 종목이
    entry_tranches개월에 한 번만 점검됩니다 — 월 1회 리밸런싱으로 잰
    백테스트와 다른 전략이 되고, 진입이 끝날 때까지 몇 달간 순위에서
    밀려난 종목을 들고 있게 됩니다. 그래서 쓰지 않습니다.

    '등분정리필요'는 상태가 지금 등분 수보다 잘게 쪼개져 있다는 뜻입니다
    — merge_slots()로 합친 뒤에 rebalance를 부르세요. 안 합치면 0번 등분의
    종목만 손보고 나머지는 영구히 방치됩니다.

    n(목표 종목 수)을 주면 '미매수 표시는 없는데 종목 수가 모자란' 계좌도
    진입 중으로 봅니다. 그런 상태는 실제로 생깁니다 — 체결이 덜 됐거나,
    보유 목록으로 resync를 돌려 미매수 표시가 지워졌을 때입니다. n을 안
    보면 58종목짜리 계좌를 '진입 완료'로 읽고 남은 42종목을 한 달에
    몰아서 사라는 주문서가 나옵니다.
    """
    tr_e = max(1, int(entry_tranches))
    tr_r = max(1, int(tranches))
    목표 = max(0, int(n))
    # 한 회차 몫 — 올림이라 마지막 달에 몰리지 않습니다 (100/3 → 34,34,32).
    몫 = -(-목표 // tr_e) if (목표 > 0 and tr_e > 1) else 0

    st = load_state(table)
    if st.empty:
        return {"단계": "첫진입", "등분수": tr_r, "최대매수": 몫,
                "미매수": 0, "보유종목수": 0, "등분정리필요": False}

    amt = pd.to_numeric(st["기준금액"], errors="coerce")
    slots_all = pd.to_numeric(st["등분"], errors="coerce").dropna()
    쪼개짐 = bool(len(slots_all)) and int(slots_all.max()) >= tr_r
    미매수 = int((amt == 0.0).sum())
    보유 = len(st) - 미매수          # 자리만 잡아 둔 종목은 보유가 아닙니다

    if 미매수 or (목표 > 0 and 보유 < 목표):
        return {"단계": "진입중", "등분수": tr_r, "최대매수": 몫,
                "미매수": 미매수, "보유종목수": 보유,
                "등분정리필요": 쪼개짐}
    return {"단계": "운용", "등분수": tr_r, "최대매수": 0,
            "미매수": 0, "보유종목수": 보유, "등분정리필요": 쪼개짐}

def merge_slots(table: str = STATE, *, tranches: int = 1) -> int:
    """상태의 등분을 하나로 합칩니다. 바꾼 종목 수를 돌려줍니다.

    진입 분할이 끝나 등분 수를 줄일 때 씁니다 (미국: 4 → 1). 1로 합치는
    경우만 다룹니다 — 4를 2로 줄이는 건 어느 종목을 어느 등분에 남길지가
    포트폴리오 구성 문제라 코드가 혼자 정하면 안 됩니다.
    """
    tr = max(1, int(tranches))
    if tr != 1:
        raise ValueError(
            f"등분 {tr}로 합치는 건 지원하지 않습니다 — 1만 됩니다. "
            "중간값으로 줄이려면 보유 목록으로 seed를 다시 돌리세요.")
    st = load_state(table)
    if st.empty:
        return 0
    n_changed = int((pd.to_numeric(st["등분"], errors="coerce").fillna(0)
                     != 0).sum())
    if not n_changed:
        return 0
    st = st.copy()
    st["등분"] = 0
    _write(table, st)
    return n_changed


def rebalance(picks: pd.DataFrame, *, n: int = 100, tranches: int = 4,
              today: date | None = None, symbol: str = "종목코드",
              name: str = "종목명", sector: str = "SEC_NM_KOR",
              capital: float = 0.0, close: str = "종가",
              hold_universe=None, cash: float = 0.0,
              table: str = STATE, slot_offset: int = 0,
              weighting: str = "equal", max_weight: float = 0.0,
              vol: str = "VOL", staged_first: bool | None = None,
              slot: int | None = None, max_buys: int = 0) -> dict:
    """모델 순위표(picks)를 받아 이번 회차 주문을 계산하고 상태를 갱신합니다.

    picks는 qvm 오름차순(좋은 종목이 위)으로 정렬돼 있어야 합니다.

    capital > 0 이면 종목당 배정액(capital ÷ n)으로 매수 수량을 계산하고,
    1주 가격이 배정액보다 비싼 종목은 후보에서 빼고 다음 순위로 채웁니다.

    cash > 0 이면 '투입 대기 현금'으로 봅니다. 수익 재투자나 추가 입금으로
    종목당 배정액이 조금 커졌을 때, 무매매 밴드(±20%) 때문에 아무것도 사지
    않고 현금만 쌓이는 걸 막습니다. 이번 등분 몫(cash ÷ 등분수)만 쓰고,
    가장 미달인 종목부터 채웁니다 — 한 주에 몰아넣지 않습니다.

    hold_universe를 주면 순위 버퍼로 동작합니다 — 살 때는 picks 상위 n위
    안에서만 고르고, 팔 때는 hold_universe 밖으로 밀려나야 팝니다. 백테스트와
    같은 규칙이어야 하므로 반드시 같은 값을 쓰세요(model_kr_hold.parquet).

    slot을 주면 이번에 손볼 등분을 그 번호로 **못 박습니다**. 안 주면
    current_slot(ISO 주차 % 등분수)으로 고릅니다. 주 1회 실행이면 주차가
    등분을 정확히 한 바퀴 돌리므로 그게 맞지만, 월 1회 실행에서는 달마다
    주차가 4~5주씩 뛰어 등분이 건너뛰거나 겹칩니다.

    max_buys > 0 이면 이번 회차 **신규 매수를 그 종목 수까지만** 냅니다.
    매도·비중조절은 제한하지 않습니다 — 초기 진입을 여러 달에 나눠
    들어가면서도 리밸런싱은 매달 전체에 돌게 하는 장치입니다. 자리가
    남으면 다음 회차에 순위대로 채웁니다.
    """
    today = today or date.today()
    tranches = max(1, int(tranches))
    sizes = _sizes(n, tranches)

    picks = picks.copy()
    picks[symbol] = picks[symbol].map(_code)
    info = picks.drop_duplicates(symbol).set_index(symbol)

    price_map = None
    if close in info.columns:
        price_map = {str(k): float(v) for k, v in
                     pd.to_numeric(info[close], errors="coerce").items()
                     if pd.notna(v)}
    vol_map = None
    if vol in info.columns:
        vol_map = {str(k): float(v) for k, v in
                   pd.to_numeric(info[vol], errors="coerce").items()
                   if pd.notna(v)}

    ranked_all = picks[symbol].tolist()
    # 종목별 목표 금액 — 비중 방식이 여기서 반영됩니다
    rank_map, universe_n = None, 0
    if "전체순위" in info.columns:
        rank_map = {str(k2): float(v) for k2, v in
                    pd.to_numeric(info["전체순위"], errors="coerce").items()
                    if pd.notna(v)}
        if "전체종목수" in info.columns:
            universe_n = int(pd.to_numeric(info["전체종목수"],
                                           errors="coerce").max() or 0)
    amounts = target_amounts(ranked_all, capital=float(capital or 0.0), n=n,
                             weighting=weighting, price_map=price_map,
                             vol_map=vol_map, cap=float(max_weight or 0.0),
                             rank_map=rank_map, universe_n=universe_n,
                             lot_tol=config.LOT_TOLERANCE)
    avg_unit = (float(capital) / max(n, 1)) if capital and capital > 0 else 0.0

    def amount_of(c):
        return amounts.get(c, avg_unit)

    ranked, too_pricey = _affordable(ranked_all, price_map, amount_of)
    # '가격 때문에 빠진 종목'은 **상위 n위 안에서** 세야 의미가 있습니다.
    # 모델 파일을 200종목으로 늘린 뒤로는 101~200위의 꼬리 종목까지 세어
    # 33종목처럼 부풀려 나왔습니다 — 꼬리 종목의 목표액은 꼴찌 배정액이라
    # 조금만 비싸도 걸립니다. 실제로 포트폴리오에 영향을 주는 건 상위 n위
    # 안에서 빠진 것뿐입니다(그 자리를 다음 순위로 메우니까요).
    _over = set(too_pricey)
    too_pricey_top = [c for c in ranked_all[:n] if c in _over]
    target = ranked[:max(n * 2, n + sum(sizes))]
    unit = avg_unit          # 요약 표시용 평균 배정액

    state = load_state(table)
    first = state.empty

    trims: list[dict] = []          # 유지하지만 비중을 조절할 종목
    cash_orders: list[dict] = []    # 투입 대기 현금으로 채우는 주문
    if first:
        # 첫 실행 — 순위를 등분에 번갈아 나눠 어느 한 등분만 상위권을
        # 독차지하지 않게 합니다.
        #
        # staged_first면 **이번 차례 등분만** 사고 나머지는 '배정만' 해 둡니다
        # (기준금액 0 = 아직 안 산 종목). 그러면 4주에 걸쳐 들어갑니다.
        # 끄면 전액을 하루에 넣습니다 — 백테스트 첫 회차와 같은 구조지만
        # 전 재산이 그 하루의 주가에 걸립니다. 어느 쪽이 맞다고 숫자가
        # 말해주지 않으므로(진입 시점은 기대값이 아니라 분산 문제입니다)
        # 기본값은 분할이고, 설정으로 바꿉니다.
        staged = (config.STAGED_FIRST if staged_first is None
                  else bool(staged_first))
        slot_used = ((int(slot) % max(1, tranches) if slot is not None
                      else current_slot(tranches, today, offset=slot_offset))
                     if (staged and tranches > 1) else None)
        rows, buys = [], []
        for i, code in enumerate(target[:n]):
            j = i % tranches
            now = slot_used is None or j == slot_used
            # 신규 매수 상한 — 순위 상위부터 이번 회차 몫만 담고 나머지는
            # 자리만 잡아 둡니다(기준금액 0 = 아직 안 산 종목).
            if now and max_buys and max_buys > 0:
                now = len(buys) < int(max_buys)
            rows.append({"종목코드": code, "등분": j, "편입일": today,
                         "기준금액": (amount_of(code) if (now and unit > 0)
                                   else (0.0 if not now else np.nan))})
            if now:
                buys.append(code)
        new_state = pd.DataFrame(rows)
        sells, keeps = [], []
    else:
        slot_used = (int(slot) % max(1, tranches) if slot is not None
                     else current_slot(tranches, today, offset=slot_offset))
        mine = state[state["등분"] == slot_used]["종목코드"].tolist()
        others = state[state["등분"] != slot_used]["종목코드"].tolist()
        buy_set = set(target[:n])
        # 유지 판정은 넓은 명단으로 (순위 버퍼). 안 주면 예전처럼 상위 n위.
        hold_set = ({_code(c) for c in hold_universe}
                    if hold_universe is not None and len(hold_universe)
                    else buy_set)
        base = dict(zip(state["종목코드"], pd.to_numeric(state["기준금액"],
                                                     errors="coerce")))

        # 기준금액 0 = 분할 진입에서 '배정만 했고 아직 안 산' 종목입니다.
        # 들고 있지 않으므로 매도 대상이 아니고, 비중 조절 대상도 아닙니다.
        # 이번 차례면 아래 매수 로직이 순위대로 다시 집어 올립니다(상위 n위
        # 밖으로 밀려났다면 그냥 빠지고 다른 종목이 들어옵니다 — 산 적이
        # 없으니 팔 것도 없습니다).
        pending = {c for c in mine
                   if base.get(c) is not None
                   and pd.notna(base.get(c)) and float(base.get(c)) == 0.0}
        mine = [c for c in mine if c not in pending]

        keeps = [c for c in mine if c in hold_set]      # 버퍼 안이면 그대로
        sells = [c for c in mine if c not in hold_set]

        # 목표 비중으로 1주도 담을 수 없는 종목은 들고 있을 수 없습니다.
        # (종목당 30만원인데 1주가 50만원이면 1%를 만들 방법이 없습니다)
        if unit > 0 and price_map:
            unholdable = [c for c in keeps
                          if (price_map.get(c) or 0) > amount_of(c)]
            if unholdable:
                keeps = [c for c in keeps if c not in set(unholdable)]
                sells += unholdable

        # ── 비중 조절 ────────────────────────────────────────
        # 유지하는 종목이라도 금액이 목표에서 크게 벗어나 있으면 맞춰야
        # 합니다. 이게 없으면 전환이 막힙니다: 삼성전자가 전체의 21%인데
        # '상위 100위라서 유지'로 끝내면, 그 등분을 팔아 나온 돈이 25종목을
        # 사기에 모자랍니다. 넘치는 만큼 덜어내야 새 종목을 살 돈이 생깁니다.
        #
        # ±20% 밴드를 둡니다. 몇 %p 차이로 매번 사고팔면 거래세(0.20%)만
        # 나갑니다.
        if unit > 0 and price_map:
            for c in keeps:
                cur, px = base.get(c), price_map.get(c)
                if not px or px <= 0 or cur is None or not np.isfinite(cur):
                    continue
                tgt = amount_of(c)
                if not tgt or tgt <= 0:
                    continue
                gap = cur - tgt
                if abs(gap) <= tgt * BAND:
                    continue
                qty = int(abs(gap) // px)
                if qty <= 0:
                    continue
                trims.append({"종목코드": c, "구분": "비중축소" if gap > 0 else "비중확대",
                              "수량": qty, "주가": px,
                              "현재기준": round(cur), "목표": round(tgt)})

        # 새로 담는 건 상위 n위에서만 — 버퍼 구간(n위~버퍼)은
        # '들고 있으면 유지, 없으면 안 산다'는 중립 구간입니다.
        # ── 투입 대기 현금 ──────────────────────────────────
        # 밴드는 '목표에서 조금 벗어난 걸 되돌리지 말자'는 규칙입니다. 그런데
        # 수익이 쌓여 배정액이 30만→33만(+10%)이 되면 전 종목이 밴드 안이라
        # 아무것도 안 사고 현금만 늘어납니다. 그래서 현금이 있을 때는 밴드를
        # 건너뛰고, 목표에 가장 모자란 종목부터 채웁니다.
        cash_orders: list[dict] = []
        # 분할 진입 중이면 미매수 종목이 '그 현금으로 살 계획'입니다. 그 돈을
        # 현금 예산으로 또 잡으면 같은 돈을 두 번 쓰려고 합니다(예: 남은 현금
        # 773만을 등록하면 이번 주에 미매수 25종목 250만 + 현금투입 193만 =
        # 443만 주문이 나갑니다). 그래서 계획분을 먼저 빼둡니다.
        pending_all = int((pd.to_numeric(state["기준금액"], errors="coerce")
                           == 0).sum())
        reserved = pending_all * unit if unit > 0 else 0.0
        free_cash = max(0.0, float(cash) - reserved)
        budget = free_cash / max(1, tranches)
        if budget > 0 and unit > 0 and price_map:
            gaps = []
            for c in keeps:
                cur, px = base.get(c), price_map.get(c)
                if not px or px <= 0 or cur is None or not np.isfinite(cur):
                    continue
                tgt = amount_of(c)
                if tgt and tgt - cur > 0:
                    gaps.append((tgt - cur, c, px, tgt))
            gaps.sort(reverse=True)
            spent = 0.0
            for gap, c, px, tgt in gaps:
                # 목표 '정확히'까지만 채우면 1주도 못 사는 일이 생깁니다.
                # 배정액 34.2만 · 기준 33만 · 주가 3만이면 부족분이 1.2만이라
                # 1주(3만)가 안 들어갑니다. 밴드가 ±20%를 허용하니 밴드 위끝
                # 까지 채웁니다 — 덜 담긴 종목에 자연스럽게 몰리게 됩니다.
                ceiling = tgt * (1 + BAND) - cur
                room = min(max(gap, ceiling), budget - spent)
                qty = int(room // px)
                if qty <= 0:
                    continue
                spent += qty * px
                cash_orders.append({"종목코드": c, "구분": "현금투입",
                                    "수량": qty, "주가": px})
                if budget - spent < px:
                    break

        blocked = set(keeps) | set(others)
        need = sizes[slot_used] - len(keeps)

        # ── 목표 종목 수를 전체로도 지킵니다 ──────────────────
        # 위의 need는 **이번 등분**만 봅니다. 그래서 다른 등분이 넘쳐 있으면
        # 전체가 목표를 넘은 채로 영원히 안 줄어듭니다 (2026-11-04 실측:
        # 한국 main이 등분 {0:25, 1:28, 2:25, 3:25} = 103종목. 등분 1은
        # need가 -3이라 안 사지만, 등분 0에서 2종목이 빠지면 need=2로 다시
        # 채워 103으로 돌아갑니다 — 한 방향으로만 쌓입니다).
        #
        # 고치는 방식: **넘친 종목을 팔지 않습니다.** 순위 버퍼 안에 있다는
        # 건 모델이 들고 있어도 된다고 판단한 것이고, 초과라는 이유로 팔면
        # 거래비용만 나갑니다. 대신 전체가 목표를 넘어 있는 동안 **새로
        # 사지 않고**, 리밸런싱으로 빠지는 만큼만 채웁니다. 매주 2종목쯤
        # 교체되니 103 → 100은 2주 안에 저절로 맞습니다.
        #
        # 여유 자리 = 목표 - (안 건드리는 등분) - (이번 등분에서 유지할 것).
        # 미매수(기준금액 0) 종목도 others에 들어 있으면 '예약된 자리'라
        # 자리를 차지하는 게 맞습니다 — 분할 진입이 100종목을 미리 배정해
        # 두는 방식이라 이 계산이 진입 경로를 그대로 통과합니다.
        room = n - len(others) - len(keeps)
        if room < need:
            if room < 0:
                log.info("보유 %d종목이 목표 %d종목을 넘어 이번 회차 신규 "
                         "매수를 쉽니다 — 빠지는 종목만큼만 채웁니다 "
                         "(초과 %d종목)",
                         len(others) + len(keeps), n, -room)
            need = room

        # 진입 중에는 매수만 묶습니다 — 위의 매도·비중조절은 이미 이번
        # 회차에서 전부 계산됐습니다.
        if max_buys and max_buys > 0:
            need = min(need, int(max_buys))
        buys = [c for c in target[:n] if c not in blocked][:max(need, 0)]
        if len(buys) < max(need, 0):   # 상위 n위가 모자라면 그 밖에서 보충
            buys += [c for c in target if c not in blocked
                     and c not in set(buys)][:max(need, 0) - len(buys)]

        kept = state[state["등분"] != slot_used]
        # 이번에 손본 등분은 전부 목표 금액에 맞춰졌으므로 기준금액을 갱신합니다.
        # 안 건드린 등분은 예전 기준금액을 그대로 둡니다 — 그 등분 차례가
        # 올 때 다시 맞춥니다.
        rows = [{"종목코드": c, "등분": slot_used,
                 "편입일": state.loc[state["종목코드"] == c, "편입일"].iloc[0],
                 "기준금액": (amount_of(c) if unit > 0
                           else base.get(c, np.nan))}
                for c in keeps]
        rows += [{"종목코드": c, "등분": slot_used, "편입일": today,
                  "기준금액": (amount_of(c) if unit > 0 else np.nan)}
                 for c in buys]
        state_cols = ["종목코드", "등분", "편입일", "기준금액"]
        new_state = pd.concat([kept[state_cols],
                               pd.DataFrame(rows, columns=state_cols)],
                              ignore_index=True)

    # 이름·섹터를 붙여 저장 (사람이 읽을 수 있게)
    new_state["종목명"] = new_state["종목코드"].map(
        info[name] if name in info.columns else {})
    new_state["섹터"] = new_state["종목코드"].map(
        info[sector] if sector in info.columns else {})
    new_state["편입일"] = pd.to_datetime(new_state["편입일"])
    _write(table, new_state)

    # 팔 종목은 모델 상위권에서 밀려났으니 picks에 없습니다. 이름을 info에서만
    # 찾으면 매도 줄이 종목코드만 남은 빈 줄이 됩니다 — 22개를 코드만 보고
    # 팔라는 주문서가 됩니다. 보유 상태에 저장해 둔 이름으로 메웁니다.
    held_name = dict(zip(state["종목코드"], state.get("종목명", pd.Series(dtype=str))))
    held_sector = dict(zip(state["종목코드"], state.get("섹터", pd.Series(dtype=str))))

    def _label(c, col, fallback):
        if c in info.index and col in info.columns and pd.notna(info.at[c, col]):
            return info.at[c, col]
        v = fallback.get(c)
        return v if isinstance(v, str) and v.strip() else ""

    def rows_for(codes, kind):
        out = []
        for c in codes:
            r = info.loc[c] if c in info.index else None
            px = (price_map or {}).get(c)
            # 매수는 배정액 ÷ 주가를 내림. 매도는 그 종목을 전부 비우므로
            # 수량을 여기서 정하지 않습니다 — 보유 수량은 증권사 앱에 있습니다.
            qty = None
            if kind == "매수" and unit > 0 and px and px > 0:
                qty = int(amount_of(c) // px)
            out.append({"구분": kind, "종목코드": c,
                        "종목명": _label(c, name, held_name),
                        "섹터": _label(c, sector, held_sector),
                        "주가": (round(px) if px else None),
                        "수량": ("전량" if kind == "매도" else qty),
                        "예상금액": (round(qty * px) if qty and px else None),
                        "qvm": (round(float(r["qvm"]), 4)
                                if r is not None and "qvm" in info.columns
                                and pd.notna(r["qvm"]) else None)})
        return out

    def trim_rows():
        out = []
        for t in trims:
            c = t["종목코드"]
            r = info.loc[c] if c in info.index else None
            out.append({"구분": t["구분"], "종목코드": c,
                        "종목명": _label(c, name, held_name),
                        "섹터": _label(c, sector, held_sector),
                        "주가": round(t["주가"]),
                        "수량": t["수량"],
                        "예상금액": round(t["수량"] * t["주가"]),
                        "qvm": (round(float(r["qvm"]), 4)
                                if r is not None and "qvm" in info.columns
                                and pd.notna(r["qvm"]) else None)})
        return out

    ORDER_COLS = ["구분", "종목코드", "종목명", "섹터", "주가", "수량", "예상금액", "qvm"]
    # 거래가 없는 주에도 컬럼은 있어야 합니다. 빈 DataFrame을 그냥 돌려주면
    # 받는 쪽에서 orders["구분"]이 KeyError로 터집니다.
    def cash_rows():
        out = []
        for t in cash_orders:
            c = t["종목코드"]
            r = info.loc[c] if c in info.index else None
            out.append({"구분": "현금투입", "종목코드": c,
                        "종목명": _label(c, name, held_name),
                        "섹터": _label(c, sector, held_sector),
                        "주가": round(t["주가"]), "수량": t["수량"],
                        "예상금액": round(t["수량"] * t["주가"]),
                        "qvm": (round(float(r["qvm"]), 4)
                                if r is not None and "qvm" in info.columns
                                and pd.notna(r["qvm"]) else None)})
        return out

    orders = pd.DataFrame(rows_for(sells, "매도") + trim_rows() + cash_rows()
                          + rows_for(buys, "매수"), columns=ORDER_COLS)

    # 이번 주 현금 수지 — 파는 돈으로 사는 돈을 댈 수 있는지.
    # 모자라면 사람이 알아야 합니다. 조용히 주문서를 내밀면 증권사 앱에서
    # 주문이 거부되고, 그게 왜인지 알 수가 없습니다.
    매도대금 = sum(float(t["수량"]) * float(t["주가"])
                for t in trims if t["구분"] == "비중축소")
    매수대금 = sum(float(r["예상금액"] or 0) for r in rows_for(buys, "매수"))
    매수대금 += sum(float(t["수량"]) * float(t["주가"])
                 for t in trims if t["구분"] == "비중확대")
    매수대금 += sum(float(t["수량"]) * float(t["주가"]) for t in cash_orders)

    return {
        "첫실행": first,
        "이번등분": slot_used,
        "등분수": tranches,
        "목표종목수": n,
        # 미매수(기준금액 0)는 아직 들고 있는 게 아닙니다.
        "보유종목수": int((pd.to_numeric(new_state["기준금액"], errors="coerce")
                       .fillna(-1) != 0).sum()),
        "배정완료종목수": len(new_state),
        "미매수": int((pd.to_numeric(new_state["기준금액"], errors="coerce")
                    == 0).sum()),
        "매도": len(sells), "매수": len(buys), "유지": len(keeps),
        "비중조절": len(trims),
        "현금투입": len(cash_orders),
        "현금투입금액": round(sum(t["수량"] * t["주가"] for t in cash_orders)),
        "이번주현금예산": round(locals().get("budget", 0.0)),
        "미매수예약금액": round(locals().get("reserved", 0.0)),
        "비중방식": weighting,
        "평균배정액": round(unit) if unit > 0 else None,
        "종목당배정액": round(unit) if unit > 0 else None,   # 하위호환
        "배정액범위": ((round(min(amounts.values())), round(max(amounts.values())))
                  if amounts else None),
        "가격초과제외": len(too_pricey_top),
        "가격초과제외_명단전체": len(too_pricey),
        # 전량매도 종목의 금액은 보유 수량을 몰라 셀 수 없습니다.
        # 그래서 '비중축소로 확보되는 금액'만 셉니다 — 하한입니다.
        "확보금액_하한": round(매도대금),
        "필요금액": round(매수대금),
        "orders": orders,
        "holdings": new_state.sort_values(["등분", "종목코드"]).reset_index(drop=True),
    }

CAPITAL = "kor_capital"      # main 프로필 (기준일 · 평가액 · 현금 · 총자본)
TRADES = "kor_trades"        # 주문 원장 (계좌별 · 쌓임)
HOLDINGS_LOG = "kor_holdings_log"   # 재동기화 시점의 종목별 평가금액
# ↑ 호환용으로 남겨 둡니다. 실제로는 _hold_log()를 쓰세요 — 시장을 봅니다.


def log_trades(orders, *, account: str, today: date | None = None,
               table: str = TRADES) -> int:
    """주문서가 낸 주문을 원장에 쌓습니다 (덮어쓰지 않음).

    성과를 보려면 '무엇을 언제 얼마에 사고팔았는지'가 남아 있어야 합니다.
    상태 테이블은 지금 보유만 담고 팔린 종목은 사라지므로, 이 기록이 없으면
    실현손익을 영구히 계산할 수 없습니다. 주문서 엑셀·json은 매주 같은
    이름으로 덮어써지니 그것도 기록이 되지 못합니다.

    여기 들어가는 주가·수량은 주문서의 **계획값**입니다. 실제 체결가는
    다를 수 있고, 체결가/체결수량이 비어 있으면 '계획값으로 추정'한다는
    뜻입니다. 체결 내역을 넣으면 그때부터 실제 값으로 계산됩니다.
    """
    today = today or date.today()
    if orders is None or not len(orders):
        return 0
    df = orders.copy()
    qty = pd.to_numeric(df.get("수량"), errors="coerce")
    rows = pd.DataFrame({
        "기준일": pd.Timestamp(today),
        "계좌": str(account),
        "구분": df["구분"].astype(str),
        "종목코드": df["종목코드"].map(_code),
        "종목명": df.get("종목명", "").astype(str),
        "섹터": df.get("섹터", "").astype(str),
        "주가": pd.to_numeric(df.get("주가"), errors="coerce"),
        "수량": qty,
        "예상금액": pd.to_numeric(df.get("예상금액"), errors="coerce"),
        "메모": np.where(qty.isna(), df["구분"].astype(str).radd("수량미정 "), ""),
        "체결가": np.nan, "체결수량": np.nan,
        "체결일": pd.NaT,
    })
    rows["등분"] = pd.NA
    # 같은 날 같은 계좌의 같은 종목·구분이 두 번 나오면 뒤엣것만 남깁니다
    # (같은 주에 두 번 돌린 경우 — 중복 주문이 쌓이면 안 됩니다).
    rows = rows.drop_duplicates(subset=["기준일", "계좌", "종목코드", "구분"],
                                keep="last")
    return _upsert(table, rows)


_FILL_WORDS = {
    "종목코드": ("종목코드", "코드", "티커", "code", "ticker", "단축코드"),
    "종목명": ("종목명", "종목", "이름", "name"),
    "구분": ("구분", "매매", "매도수", "주문구분", "거래구분", "side"),
    "체결수량": ("체결수량", "체결량", "수량", "주문수량", "qty"),
    "체결가": ("체결가", "체결단가", "단가", "평균단가", "가격", "price"),
    # 체결일이 있으면 받습니다. 없으면 record_fills가 **주문 날짜**로 채웁니다
    # (실행한 날이 아닙니다 — 아래 record_fills의 주석을 보세요).
    "체결일": ("체결일", "거래일", "주문일", "일자", "날짜", "date"),
}


def parse_fills(src) -> pd.DataFrame:
    """증권사 체결내역을 붙여넣은 그대로 읽습니다.

    필요한 것은 네 가지입니다 — 어느 종목(코드 또는 이름), 사고팔았는지,
    몇 주, 얼마에. 헤더가 있으면 순서가 달라도 맞추고, 없으면 왼쪽부터
    종목코드·구분·체결수량·체결가로 봅니다. 숫자의 쉼표·'원'·'주'는
    떼어냅니다.

    구분 칸이 없으면 비워 둡니다 — 그때는 원장에 적힌 그 주의 주문 구분으로
    맞춥니다(매수 주문서에 있던 종목이면 매수 체결로 봅니다).
    """
    if isinstance(src, pd.DataFrame):
        df = src.copy()
    elif isinstance(src, (list, tuple)):
        df = pd.DataFrame(list(src))
    else:
        text = str(src)
        if len(text) < 4096 and "\n" not in text and "\t" not in text:
            try:
                pp = Path(text)
                if pp.exists():
                    text = pp.read_text(encoding="utf-8-sig")
            except (OSError, ValueError):
                pass
        lines = [ln for ln in text.replace("\r\n", "\n").split("\n") if ln.strip()]
        if len(lines) <= 1:
            lines = [ln for ln in _RECORD_SPLIT.split(text.strip()) if ln.strip()]
        if "\t" in lines[0]:
            parts = list(csv.reader(lines, delimiter="\t"))
        elif "," in lines[0]:
            parts = list(csv.reader(lines))
        else:
            parts = [re.split(r"\s{2,}|\s(?=\d)", ln.strip()) for ln in lines]
        parts = [[c.strip() for c in row] for row in parts
                 if any(c.strip() for c in row)]
        first = parts[0]
        idx = {}
        for i, c in enumerate(first):
            lc = str(c).lower()
            for key, words in _FILL_WORDS.items():
                if key not in idx and any(w in lc for w in words):
                    idx[key] = i
        has_header = len(idx) >= 2
        body = parts[1:] if has_header else parts
        if has_header:
            df = pd.DataFrame([{k: (r[i] if i < len(r) else "")
                                for k, i in idx.items()} for r in body])
        else:
            cols = ["종목코드", "구분", "체결수량", "체결가"]
            df = pd.DataFrame(body).iloc[:, :4]
            df.columns = cols[:df.shape[1]]

    df = df.rename(columns={c: str(c).strip() for c in df.columns})
    if "종목코드" not in df.columns and "종목명" not in df.columns:
        raise ValueError(
            "종목을 식별할 칸(종목코드 또는 종목명)을 찾지 못했습니다. "
            f"읽어낸 컬럼: {list(df.columns)}")
    if "체결수량" not in df.columns or "체결가" not in df.columns:
        raise ValueError(
            "'체결수량'과 '체결가'를 찾지 못했습니다. "
            f"읽어낸 컬럼: {list(df.columns)}")

    # 인덱스를 먼저 맞춥니다 — 빈 DataFrame에 스칼라를 넣으면 행이 0개로
    # 남아, 종목명만 있는 체결내역이 조용히 전부 사라집니다(실측 버그).
    out = pd.DataFrame(index=df.index)
    if "종목코드" in df.columns:
        _c = df["종목코드"].map(_code)
        out["종목코드"] = _c.where(_code_ok(_c), "")
    else:
        out["종목코드"] = ""
    out["종목명"] = (df["종목명"].astype(str).str.strip()
                  if "종목명" in df.columns else "")
    out["종목명"] = out["종목명"].fillna("").replace("nan", "")
    out["체결일"] = (pd.to_datetime(df["체결일"], errors="coerce")
                  if "체결일" in df.columns else pd.NaT)
    if "구분" in df.columns:
        g = df["구분"].astype(str)
        out["구분"] = np.where(g.str.contains("매도|sell|SELL"), "매도",
                            np.where(g.str.contains("매수|buy|BUY"), "매수", ""))
    else:
        out["구분"] = ""
    out["체결수량"] = df["체결수량"].map(_to_number)
    out["체결가"] = df["체결가"].map(_to_number)
    out = out[(out["체결수량"] > 0) & (out["체결가"] > 0)]
    if out.empty:
        raise ValueError("읽어낸 체결 건이 없습니다 (수량·단가가 모두 0).")
    # 같은 종목이 여러 번 체결됐으면 수량가중 평균단가로 합칩니다
    out["_금액"] = out["체결수량"] * out["체결가"]
    key = ["종목코드", "종목명", "구분"]
    g = out.groupby(key, as_index=False).agg(체결수량=("체결수량", "sum"),
                                             _금액=("_금액", "sum"),
                                             체결일=("체결일", "min"))
    g["체결가"] = g["_금액"] / g["체결수량"]
    return g.drop(columns=["_금액"]).reset_index(drop=True)


def _fill_day(f, asof_ts: pd.Timestamp) -> pd.Timestamp:
    """체결일 — 체결내역의 날짜 칸이 있으면 그걸, 없으면 주문 날짜.

    실행한 날(today)은 쓰지 않습니다. 며칠 뒤에 체결내역을 넣는 일이
    흔하고, 그러면 현금흐름이 엉뚱한 날에 찍혀 수익률이 망가집니다.
    """
    d = f.get("체결일") if hasattr(f, "get") else None
    if d is not None and pd.notna(d):
        return pd.Timestamp(d).normalize()
    return pd.Timestamp(asof_ts).normalize()


def record_fills(src, *, account: str, today: date | None = None,
                 asof: date | None = None, table: str = TRADES,
                 state_table: str | None = None) -> dict:
    """체결내역을 원장의 그 주 주문에 채워 넣습니다.

    asof를 주지 않으면 그 계좌의 **가장 최근 주문 날짜**에 채웁니다(보통
    이번 주 주문서). 원장에 없던 종목이 체결돼 있으면 '원장밖' 주문으로
    새로 적습니다 — 직접 사신 종목도 성과에 들어가야 하니까요.

    **체결일은 '이 함수를 돌린 날'이 아닙니다.** 체결내역에 날짜 칸이 있으면
    그걸 쓰고, 없으면 주문 날짜(asof)를 씁니다.

    왜 중요한가 (2026-10-21 실측 사고): 예전에는 체결일에 `today`를 적었습니다.
    그러면 10/16에 산 주식의 현금흐름이 10/21에 찍힙니다. 시간가중수익률은
    `(평가액 - 그날 입출금) / 어제 평가액`으로 재는데, 평가액은 재동기화
    스냅샷(10/12·10/18)에서 오고 현금흐름만 10/21에 있으니, 주식을 산 것이
    통째로 **수익**으로 계산됐습니다. 분할 진입 중이던 배우자 계좌가 9일에
    +93.57%로 찍혔습니다. 실제 손익은 -145,625원이었습니다.

    **state_table을 주면 못 산 신규 매수를 보유 상태에서 '미매수'로 돌립니다.**
    주문서를 만들 때 상태는 '적힌 대로 다 샀다'고 가정하고 바뀝니다. 체결
    내역에 없는 매수를 그대로 두면 장부에만 있는 종목이 되고, 그 등분 차례가
    다시 오면 순위가 밀린 그 종목을 **팔라는 주문**이 나옵니다 (2026-11-27
    실측: 은진 계좌 매도 4종목이 계좌에 없는 종목이었습니다). 미매수(기준금액
    0)는 팔 대상이 아니고, 그 등분 차례에 아직 순위 안이면 다시 사라고
    나오고 밀렸으면 조용히 빠집니다 — 주문서에 적힌 "못 산 종목은 다음
    차례에 채웁니다"가 실제로 그렇게 됩니다.
    """
    today = today or date.today()
    fills = parse_fills(src)
    log = store.read(table)
    if log.empty:
        raise ValueError("주문 원장이 비어 있습니다 — 주문서를 먼저 만드세요.")
    log["기준일"] = pd.to_datetime(log["기준일"])
    mine = log[log["계좌"].astype(str) == str(account)]
    if mine.empty:
        raise ValueError(f"{account} 계좌의 주문 기록이 없습니다.")
    asof_ts = (pd.Timestamp(asof) if asof is not None
               else mine["기준일"].max())
    week = mine[mine["기준일"] == asof_ts].copy()
    if week.empty and asof is not None:
        # 파일 이름의 날짜는 보통 **올린 날**입니다. 주문서는 그보다 하루이틀
        # 앞이라, 그 날짜에 정확히 맞는 주문이 없으면 일주일 안쪽의 가장
        # 최근 주문서에 채웁니다. 예전에는 통째로 '원장밖 체결'이 되어 주문
        # 행은 영영 체결 안 된 채 남았습니다 (2026-11-28 실측: 11/27 주문서의
        # 체결내역을 fills_alt_2026-11-28.csv로 올려 전부 원장밖으로 들어갔고,
        # 상수 계좌 원장의 '미체결'이 148건까지 쌓여 있었습니다).
        orders = mine[~mine["메모"].astype(str).str.contains("원장밖", na=False)] \
            if "메모" in mine.columns else mine
        near = orders.loc[(orders["기준일"] <= asof_ts)
                          & (orders["기준일"] >= asof_ts - pd.Timedelta(days=7)),
                          "기준일"]
        if len(near):
            asof_ts = near.max()
            week = mine[mine["기준일"] == asof_ts].copy()
    if week.empty and asof is None:
        raise ValueError(f"{asof_ts:%Y-%m-%d} 날짜의 주문이 없습니다.")
    # asof를 명시했는데 그 날 주문이 없으면(원장이 생기기 전 거래) 체결내역
    # 자체를 기록으로 남깁니다. 계획가는 없지만 실제 체결은 성과에 들어갑니다.

    by_code = {_code(c): i for i, c in week["종목코드"].items()}
    by_name = {}
    for i, nm in week["종목명"].items():
        if isinstance(nm, str) and nm.strip():
            by_name.setdefault(nm.strip(), i)

    matched, extra, used = [], [], set()
    for _, f in fills.iterrows():
        i = by_code.get(f["종목코드"]) if f["종목코드"] else None
        if i is None:
            i = by_name.get(str(f["종목명"]).strip())
        if i is None or i in used:
            extra.append(f)
            continue
        used.add(i)
        matched.append((i, f))

    upd = log.copy()
    for i, f in matched:
        upd.loc[i, "체결가"] = float(f["체결가"])
        upd.loc[i, "체결수량"] = float(f["체결수량"])
        upd.loc[i, "체결일"] = _fill_day(f, asof_ts)
    rows = []
    for f in extra:
        rows.append({"기준일": asof_ts, "계좌": account,
                     "구분": f["구분"] or "매수",
                     "종목코드": f["종목코드"] or "", "종목명": f["종목명"],
                     "섹터": "", "주가": np.nan, "수량": np.nan,
                     "예상금액": np.nan, "등분": pd.NA,
                     "메모": "원장밖 체결 (주문서에 없던 종목)",
                     "체결가": float(f["체결가"]),
                     "체결수량": float(f["체결수량"]),
                     "체결일": _fill_day(f, asof_ts)})
    # 안 채워진 주문 — 체결내역에 없으니 **일어나지 않은 거래**입니다.
    # 여기에 표시를 남기지 않으면 체결가가 비어 있는 행을 '계획값으로 추정'
    # 으로 읽어, 실제로는 못 판 종목을 계획가에 팔았다고 계산합니다
    # (실측: 10/7 주문서의 매도 4종목은 계좌에 없어서 못 팔았습니다).
    left = week.index.difference(pd.Index(used))
    # 이미 체결가가 들어 있는 행은 미체결이 아닙니다 — 고친 줄 하나만 다시
    # 올리는 경우가 있습니다(예: 체결단가 오타 수정). 그때 나머지 행을
    # 미체결로 찍고 못 산 매수로 되돌리면 멀쩡한 보유가 장부에서 빠집니다.
    _filled = pd.to_numeric(upd.loc[left, "체결가"], errors="coerce").notna() \
        if len(left) else pd.Series(dtype=bool)
    left = left[~_filled.to_numpy()] if len(left) else left
    for i in left:
        memo = str(upd.loc[i, "메모"] or "")
        if "미체결" not in memo:
            upd.loc[i, "메모"] = (memo + " · " if memo else "") + \
                "미체결 (체결내역에 없음)"
    if rows:
        upd = pd.concat([upd, pd.DataFrame(rows)], ignore_index=True)
    _write(table, upd)

    unbought = []
    if state_table and len(left):
        unbought = _unfilled_buys_to_pending(
            state_table, week.loc[left], asof_ts)

    return {"체결반영": len(matched), "원장밖": len(rows),
            "미체결": int(len(left)), "기준일": f"{asof_ts:%Y-%m-%d}",
            "미체결종목": [_code(c) for c in week.loc[left, "종목코드"]],
            "미매수로돌림": unbought}


def _unfilled_buys_to_pending(state_table: str, unfilled: pd.DataFrame,
                              asof_ts) -> list:
    """체결 안 된 신규 매수를 보유 상태에서 미매수(기준금액 0)로 돌립니다.

    그 주문이 넣은 행만 건드립니다 — 편입일이 그 주문 날짜인 행. 그 뒤에
    다시 사서 편입일이 바뀌었거나, 이미 다른 주문서가 정리한 종목은 그대로
    둡니다. 비중확대·현금투입처럼 들고 있던 종목에 더 사는 주문은 건드리지
    않습니다 — 종목은 계좌에 있고, 금액은 다음 재동기화가 맞춥니다.
    """
    buys = unfilled[unfilled["구분"].astype(str).str.strip() == "매수"]
    codes = {_code(c) for c in buys["종목코드"] if str(c).strip()}
    if not codes:
        return []
    st = load_state(state_table)
    if st.empty:
        return []
    day = pd.Timestamp(asof_ts).normalize()
    entered = pd.to_datetime(st["편입일"], errors="coerce").dt.normalize()
    base = pd.to_numeric(st["기준금액"], errors="coerce")
    hit = st["종목코드"].isin(codes) & (entered == day) & (base != 0.0)
    if not hit.any():
        return []
    st.loc[hit, "기준금액"] = 0.0
    _write(state_table, st)
    out = sorted(st.loc[hit, "종목코드"])
    log.info("체결 안 된 신규 매수 %d종목을 미매수로 돌렸습니다: %s",
             len(out), ", ".join(out[:10]))
    return out


def log_trades_from_json(src, *, account: str, table: str = TRADES) -> dict:
    """주문서 json(weekly_kr*_latest.json)에서 원장을 되살립니다.

    원장은 나중에 만들어졌으므로, 그 전에 낸 주문은 원장에 없습니다. 주문서
    json에는 기준일과 주문 목록이 그대로 남아 있어 되살릴 수 있습니다.
    """
    if isinstance(src, dict):
        d = src
    else:
        text = str(src)
        pp = Path(text)
        d = json.loads(pp.read_text(encoding="utf-8") if pp.exists() else text)
    orders = pd.DataFrame(d.get("orders") or [])
    if orders.empty:
        return {"기록": 0, "기준일": d.get("기준일"), "계좌": account}
    asof = pd.Timestamp(d.get("기준일")).date()
    n = log_trades(orders, account=account, today=asof, table=table)
    return {"기록": n, "기준일": f"{asof:%Y-%m-%d}", "계좌": account,
            "프로필확인": d.get("프로필")}


def last_order_day(account: str, *, table: str = TRADES,
                   today: date | None = None):
    """이 계좌에 주문서가 낸 주문 중 오늘 이전 가장 최근 날짜. 없으면 None.

    체결내역만으로 들어온 '원장밖' 행은 주문서가 아니라 빼고 셉니다.
    예약 실행이 늦게 도착했을 때 이미 주문서를 낸 주인지 가리는 데 씁니다.
    """
    t = pd.Timestamp(today or date.today()).normalize()
    tl = trade_log(table=table, account=account)
    if tl.empty:
        return None
    if "메모" in tl.columns:
        tl = tl[~tl["메모"].astype(str).str.contains("원장밖", na=False)]
    d = pd.to_datetime(tl["기준일"], errors="coerce").dt.normalize()
    d = d[d <= t].dropna()
    return d.max() if len(d) else None


def trade_log(table: str = TRADES, account: str | None = None) -> pd.DataFrame:
    """쌓인 주문 원장. account를 주면 그 계좌만."""
    df = store.read(table)
    if df.empty:
        return df
    df["기준일"] = pd.to_datetime(df["기준일"])
    if account:
        df = df[df["계좌"].astype(str) == str(account)]
    return df.sort_values(["기준일", "계좌", "구분", "종목코드"])



# 목표액까지 몇 달에 걸쳐 올릴지 — 기본 3개월.
RAMP_MONTHS = int(config.__dict__.get("RAMP_MONTHS", 3) or 3)


def _ramp(r, 약정: float, today: date | None = None) -> dict:
    """목표액을 향한 단계 인상. 날짜만 보고 계산하므로 몇 번 돌려도 같습니다.

        적용약정 = 시작액 + (약정액 - 시작액) x min(1, 경과개월 / 램프개월)

    목표액(=최종 약정액)과 램프시작일이 모두 있어야 동작합니다. 없으면
    약정액을 그대로 쓰므로 기존 계좌는 동작이 달라지지 않습니다.
    """
    out = {"적용약정": 약정, "목표액": 0.0, "설명": ""}
    start = r.get("램프시작일") if hasattr(r, "get") else None
    base = r.get("램프시작액") if hasattr(r, "get") else None
    if start is None or pd.isna(start) or 약정 <= 0:
        return out
    base = float(base) if base is not None and pd.notna(base) else 0.0
    if base >= 약정:
        return out
    t0 = pd.Timestamp(start).normalize()
    now = pd.Timestamp(today or date.today()).normalize()
    months = max(0, (now.year - t0.year) * 12 + (now.month - t0.month))
    n = max(1, RAMP_MONTHS)
    frac = min(1.0, months / n)
    cur = base + (약정 - base) * frac
    out["적용약정"] = float(cur)
    out["목표액"] = float(약정)
    out["설명"] = (f"{months}/{n}개월차 — 목표 {약정:,.0f} 중 {cur:,.0f} 적용"
                 + ("  (도달)" if frac >= 1.0 else ""))
    return out


def _corp_wait(day: pd.Timestamp):
    """config.KOR_CORP_ACTIONS 중 day가 권리락~신주상장 사이인 것들."""
    import perf
    for c, f, ex, new in perf._ca_items(getattr(config, "KOR_CORP_ACTIONS", {})):
        if ex <= pd.Timestamp(day).normalize() < new:
            yield c, f, ex, new


def quant_profit(prof: dict) -> dict | None:
    """퀀트 매매 수익(실현+평가) — 대시보드 '매매 수익'과 **같은 셈**입니다.

    data/의 원장·보유기록·주가로 perf.account_pnl을 돌립니다. 주문서
    워크플로는 주가(kor_price / global_price)를 이미 내려받으므로 따로
    받을 것이 없습니다. 하나라도 없으면 None — 모르는 이익을 0으로 치고
    넘어가는 게 아니라 '복리 없이' 예전 규칙으로 돌아갑니다.
    """
    import perf
    acct = str(prof["key"])
    trades = store.read(prof["trades_table"])
    if trades.empty or "계좌" not in trades.columns:
        return None
    t = trades[trades["계좌"].astype(str) == acct]
    if t.empty:
        return None
    hlog = store.read(prof["holdings_log"])
    h = (hlog[hlog["계좌"].astype(str) == acct]
         if not hlog.empty and "계좌" in hlog.columns else pd.DataFrame())
    us = str(prof["trades_table"]).startswith("us_")
    tbl, cols = (("global_price", ("Date", "Symbol", "Close")) if us
                 else ("kor_price", ("날짜", "종목코드", "종가")))
    if not store.exists(tbl):
        log.warning("복리: %s가 없어 매매 수익을 못 셉니다 — 예전 규칙으로", tbl)
        return None
    days = pd.to_datetime(t["기준일"], errors="coerce")
    if len(h):
        days = pd.concat([days, pd.to_datetime(h["기준일"], errors="coerce")])
    first = days.min() - pd.Timedelta(days=10)
    codes = set(perf._code6(t["종목코드"]))
    if len(h):
        codes |= set(perf._code6(h["종목코드"]))
    try:
        price = pd.read_parquet(
            store.path(tbl), columns=list(cols),
            filters=[(cols[0], ">=", first), (cols[1], "in", sorted(codes))])
    except Exception as e:                      # 필터를 못 쓰는 옛 파일
        log.warning("복리: 주가를 걸러 읽지 못해 전체를 읽습니다 (%s)", e)
        price = pd.read_parquet(store.path(tbl), columns=list(cols))
    price = price.rename(columns=dict(zip(cols, ("날짜", "종목코드", "종가"))))
    px = perf.price_pivot(price, codes)
    if px.empty:
        return None
    if not us:                                   # 무상증자·분할 — 대시보드와 같게
        _ca = getattr(config, "KOR_CORP_ACTIONS", {})
        trades, hlog = perf.apply_corp_actions(trades, hlog, _ca)
        px = perf.normalize_prices(px, _ca)
    if not us and hasattr(perf, "fix_holdings_qty"):   # 수량 칸 오기 — 대시보드와 같게
        hlog, _ = perf.fix_holdings_qty(hlog, px)
    m = perf.account_pnl(trades, hlog, acct, px)
    q = m["퀀트"]
    if not q["종목수"]:
        return None
    return {"매매수익": float(q["손익"]), "실현": float(q["실현"]),
            "평가": float(q["평가"]), "종목수": int(q["종목수"]),
            "주가기준일": pd.Timestamp(px.index.max()),
            "오타보정": int(m["오타보정"])}


def compound_base(cap_info: dict, profit: float | None) -> tuple[float, str]:
    """이익만 더하는 복리 — (배정 기준, 설명).

        배정 기준 = max(운용기준, 약정액 + 매매 수익 × COMPOUND_SHARE)
                    (매매 수익 > 0일 때만)

    운용기준은 이미 max(약정액, 계좌 실측)입니다. 손실이면 더하지 않아
    약정액 아래로 줄지 않습니다 (2026-12-10 결정). 이익은 절반만 더합니다
    (2026-12-20 결정, config.COMPOUND_SHARE=0.5). config.COMPOUND_GAINS가
    꺼져 있거나 매매 수익을 못 셌으면 운용기준 그대로입니다.
    """
    base = float(cap_info.get("운용기준") or 0.0)
    pledged = float(cap_info.get("약정액") or 0.0)
    share = float(config.COMPOUND_SHARE)
    if not config.COMPOUND_GAINS or pledged <= 0 or share <= 0:
        return base, ""
    if profit is None:
        return base, "매매 수익을 못 세서 복리 없이"
    if profit <= 0:
        return base, f"매매 수익 {profit:+,.0f} — 손실이라 더하지 않음"
    add = float(profit) * share
    grown = pledged + add
    if grown <= base:
        return base, (f"약정액+매매 수익의 {share:.0%} = {grown:,.0f}보다 계좌 "
                      "실측이 커서 실측 기준")
    return grown, (f"약정액 {pledged:,.0f} + 매매 수익 {profit:+,.0f}의 "
                   f"{share:.0%}({add:,.0f})")


def load_capital(table: str = CAPITAL, *, today: date | None = None) -> dict:
    """마지막 자금 기록. 없으면 빈 dict.

    today는 램프(목표액 단계 인상) 계산 기준일입니다. 안 주면 오늘입니다 —
    점검에서 날짜를 못 박으려고 받습니다. 이걸 못 받아서 "0개월차" 기대값이
    달이 바뀌자마자 깨졌습니다(2026-11-01, 미국 주문서 게이트가 막혔습니다).

    운용기준 = max(약정액, 평가액 + 예수금)

    왜 max인가: 약정액은 '이 전략에 쓰기로 한 돈'이고, 아직 계좌에 안 넣은
    돈도 포함합니다(살 때 입금하는 방식이면 예수금은 대부분 0입니다). 그래서
    분할 진입 중에는 약정액이 기준이 되고, 나중에 수익이 쌓여 평가액이 약정액
    을 넘으면 그때부터 평가액이 기준이 됩니다(복리로 배정액이 따라 커집니다).
    """
    df = store.read(table)
    if df.empty:
        return {}
    r = df.sort_values("기준일").iloc[-1]
    평가액 = float(r["평가액"])
    현금 = float(r.get("현금", 0) or 0)
    총자본 = float(r["총자본"])
    약정 = r.get("약정액")
    약정 = float(약정) if 약정 is not None and pd.notna(약정) else 0.0

    # 목표액을 향해 매달 조금씩 — 전환을 하루에 몰지 않기 위한 장치입니다.
    #
    # 왜 필요한가 (2026-10-21 실측): 미국 계좌를 약정 $30,162로 한 번에
    # 켜면 첫 주문서가 95건이 됩니다 — 42종목 신규매수 + 31종목 비중확대
    # + 22종목 비중축소, 추가 투입 $16,449. 백테스트는 119번의 진입 시점에
    # 흩어져 있어 하루 운을 평균내지만, 전환은 그 평균 안에 없는 일회성
    # 사건입니다.
    #
    # **날짜의 순수 함수로 만든 이유**: 돌릴 때마다 약정액을 조금씩 올리는
    # 방식이면 한 달에 두 번 돌리면 두 번 올라갑니다. 여기서는 '시작일로부터
    # 몇 달 지났나'로만 계산하므로 몇 번을 돌려도 같은 값이 나옵니다.
    램프 = _ramp(r, 약정, today=today)
    약정_적용 = 램프["적용약정"]
    out = {"기준일": r["기준일"], "평가액": 평가액, "현금": 현금,
           "총자본": 총자본, "약정액": 약정_적용,
           "운용기준": max(약정_적용, 총자본)}
    if 램프["목표액"]:
        out.update({"목표액": 램프["목표액"], "램프": 램프["설명"],
                    "최종약정액": 약정})
    return out


def reset_state(table: str = STATE) -> int:
    """보유 상태를 비웁니다 — **아직 한 주도 체결하지 않은 계좌만**.

    쓰는 경우: 주문서를 뽑았지만 거래하지 않았고, 설정을 바꿔 처음부터
    다시 뽑으려는 경우. 주문서를 만들면 그 시점에 "샀다"고 상태에 적히기
    때문에, 안 사고 다시 돌리면 두 번째 주문서가 '이미 보유 중'을 전제로
    나옵니다.

    이미 체결한 계좌에 쓰면 보유 이력과 등분 배정이 날아갑니다. 그 경우는
    reset이 아니라 resync(실제 보유 목록으로 다시 맞추기)를 쓰세요.
    """
    table = _guard(table)
    cols = list(store.SCHEMAS.get(table) or store.SCHEMAS["kor_portfolio"])
    before = len(load_state(table))
    _write(table, pd.DataFrame(columns=cols))
    log.info("보유 상태 초기화 — %s (%d종목 → 0)", table, before)
    return before


def set_capital(total: float, *, cash: float = 0.0, today: date | None = None,
                table: str = CAPITAL, ramp: bool = False,
                state_table: str | None = None) -> dict:
    """이 전략에 쓸 **약정 운용금액**을 적어 둡니다 (계좌 잔고가 아닙니다).

    약정액만 정하는 명령입니다. 이미 재동기화 기록이 있으면 측정값
    (평가액·예수금·총자본)은 그대로 둡니다 — 여기서 덮어쓰면 수익률이
    약정액 기준으로 계산돼 성과가 거짓이 됩니다. 측정값을 고치는 건
    resync(실제 보유 목록)뿐입니다.

    보유가 없는 새 계좌라면 측정값이 없으니 평가액 = 약정액 - 예수금으로
    채워 둡니다(첫 주문서가 배정할 금액이 필요하니까요).

    cash 기본값이 0인 이유: 상수님은 살 때 그때그때 입금하므로 예수금이
    평소 0입니다. 배정액은 예수금이 아니라 약정액에서 나오므로 0이어도
    주문서는 정상적으로 나옵니다.
    """
    today = today or date.today()
    total = float(total)
    if total <= 0:
        raise ValueError("운용금액은 0보다 커야 합니다.")
    cash = max(0.0, float(cash))
    prev = load_capital(table)

    # 자본 기록이 아직 없는데 **보유는 있는** 경우 — seed만 하고 재동기화를
    # 안 돌린 계좌입니다. 그냥 두면 '현금 total로 시작'으로 보고 평가액을
    # total - cash 로 적습니다. 그러면 램프 시작액이 0이 되어 첫 달부터
    # 전액이 배정되고, 단계 인상이 무의미해집니다.
    # (2026-10-22: 미국 두 계좌가 정확히 이 상태였습니다 — 보유 58·22종목,
    #  자본 기록 0점.)
    held = 0.0
    if not prev and state_table:
        _st = load_state(state_table)
        if len(_st):
            held = float(pd.to_numeric(_st["기준금액"],
                                       errors="coerce").fillna(0).sum())

    # ramp=True 면 목표액까지 RAMP_MONTHS에 걸쳐 올립니다. 시작액은 지금
    # 계좌에 있는 돈 — 거기서 목표까지 매달 같은 폭으로 늘립니다.
    ramp_from = ((float(prev.get("총자본") or 0.0) if prev else held)
                 if ramp else None)
    ramp_day = pd.Timestamp(today) if (ramp and ramp_from is not None
                                       and ramp_from < total) else pd.NaT
    if prev and float(prev.get("총자본") or 0) > 0:
        평가액 = float(prev["평가액"])
        현금 = float(prev["현금"]) if cash <= 0 else cash
        총자본 = 평가액 + 현금
        기준일 = prev["기준일"]
    elif held > 0:
        # 보유가 있으면 그 평가액이 실측입니다 — total로 덮지 않습니다.
        평가액, 현금, 총자본 = held, cash, held + cash
        기준일 = pd.Timestamp(today)
    else:
        cash = min(cash, total)
        평가액, 현금, 총자본 = total - cash, cash, total
        기준일 = pd.Timestamp(today)
    _upsert(table, pd.DataFrame([{
        "기준일": pd.Timestamp(기준일), "평가액": 평가액,
        "현금": 현금, "총자본": 총자본, "약정액": total,
        "램프시작일": ramp_day,
        "램프시작액": (ramp_from if pd.notna(ramp_day) else np.nan)}]))
    now = load_capital(table)             # 램프가 적용된 값을 그대로 읽습니다
    기준 = float(now.get("운용기준") or max(total, 총자본))
    적용 = float(now.get("약정액") or total)
    log.info("약정 운용금액 %.0f (계좌 실측 평가액 %.0f + 예수금 %.0f = %.0f) "
             "→ 배정 기준 %.0f%s", total, 평가액, 현금, 총자본, 기준,
             f" · {now['램프']}" if now.get("램프") else "")
    out = {"약정액": 적용, "총자본": 총자본, "평가액": 평가액, "현금": 현금,
           "운용기준": 기준, "종목당배정액": 기준 / 100}
    if now.get("목표액"):
        out.update({"목표액": now["목표액"], "램프": now["램프"]})
    return out


def resync(holdings, *, cash: float = 0.0, tranches: int = 4,
           today: date | None = None, table: str = STATE,
           capital_table: str = CAPITAL) -> dict:
    """실제 보유 평가액으로 기준금액과 운용자금을 다시 맞춥니다 — 매주.

    왜 필요한가: 기준금액은 '마지막으로 손봤을 때 맞춰 둔 값'입니다. 주가가
    오르내리고 수익이 쌓이면 실제와 벌어지고, 그 벌어진 값으로 비중 조절
    수량을 계산하면 틀린 수량이 나옵니다. 총자본도 같습니다 — 자산이 늘면
    종목당 배정액도 커져야 하는데 고정값이면 안 따라갑니다.

    왜 매주인가: 백테스트는 손보는 등분을 **그 시점의 실제 가치**로 목표
    비중에 맞춥니다(±20% 밴드). 실전에서 기준금액이 3주 묵으면 30% 오른
    종목이 '목표에 맞다'고 판정돼 덜어내지 않습니다 — 검증한 것과 다른
    전략이 됩니다. 매주 맞추는 쪽이 백테스트에 더 가깝습니다. 부수 효과로
    총자본이 주 단위로 쌓여 성과 곡선도 주간 해상도가 됩니다.

    등분 배정은 그대로 둡니다. 섞으면 그 주에 포트폴리오 전체가 움직입니다.
    """
    today = today or date.today()
    got = parse_holdings(holdings)
    if got.empty:
        raise ValueError("재동기화할 보유 종목을 읽지 못했습니다.")

    state = load_state(table)
    if state.empty:
        raise ValueError("보유 상태가 없습니다. 먼저 seed를 돌리세요.")

    have = dict(zip(got["종목코드"], got["평가금액"]))
    names = dict(zip(got["종목코드"], got["종목명"]))
    # 수량 — 주문 계산에는 쓰지 않습니다. 평가금액÷종가로 주식수를 되살리는
    # 건 종가 기준일이 하루만 어긋나도 틀어지므로, 보유 화면에 이미 있는
    # 숫자를 그대로 받아 둡니다. 일별 평가액과 교차검증에 씁니다.
    qty = {c: (float(q) if pd.notna(q) else np.nan)
           for c, q in zip(got["종목코드"], got.get("수량", pd.Series(dtype=float)))}
    # 보유 기록(holdings_log)에는 증권사 숫자를 그대로 남깁니다.
    raw_have, raw_qty = dict(have), dict(qty)
    # 무상증자·분할의 새 주식이 아직 안 들어온 기간(권리락~신주상장)은
    # 계좌에 1/배수만 보입니다. 그대로 기준금액에 넣으면 주문서가 목표의
    # 1/3로 보고 비중확대를 냅니다 (2026-12-21 슈피겐코리아: 30만 목표에
    # 11.6만으로 보여 14주를 더 사라고 했을 것). 새 주식까지 쳐서 맞춥니다.
    if not str(table).startswith("us_"):
        for c, f, ex, new in _corp_wait(pd.Timestamp(today)):
            if c in have:
                have[c] = float(have[c]) * f
                if pd.notna(qty.get(c, np.nan)):
                    qty[c] = float(qty[c]) * f
                log.info("재동기화: %s 새 주식 입고 전(%s 상장) — 평가금액·수량 ×%g",
                         c, f"{new:%m/%d}", f)

    st = state.copy()
    # 미매수(기준금액 0 — 분할 진입에서 '배정만 했고 아직 안 산' 종목)는
    # 보유 목록에 없는 게 당연합니다. 팔린 것으로 보고 지우면 분할 진입
    # 계획이 사라지고, 남은 현금을 또 쓰려는 것을 막는 가드도 같이 풀립니다.
    was_pending = set(
        state.loc[pd.to_numeric(state["기준금액"], errors="coerce") == 0,
                  "종목코드"])
    st["기준금액"] = st["종목코드"].map(have).astype(float)
    keep_pending = st["종목코드"].isin(was_pending) & st["기준금액"].isna()
    st.loc[keep_pending, "기준금액"] = 0.0

    # 목록에 없는 보유 = 이미 팔린 종목. 상태에서 뺍니다.
    gone = st[st["기준금액"].isna()]["종목코드"].tolist()
    st = st[st["기준금액"].notna()]

    # 상태에 없는 보유 = 직접 사신 종목. 가장 가벼운 등분에 넣습니다.
    extra = [c for c in got["종목코드"] if c not in set(state["종목코드"])]
    if extra:
        sums = st.groupby("등분")["기준금액"].sum().to_dict()
        for j in range(max(1, int(tranches))):
            sums.setdefault(j, 0.0)
        rows = []
        for c in sorted(extra, key=lambda x: -have[x]):
            j = int(min(sums, key=lambda k: sums[k]))
            sums[j] += have[c]
            rows.append({"종목코드": c, "등분": j, "편입일": today,
                         "기준금액": have[c], "종목명": names.get(c, ""),
                         "섹터": ""})
        st = pd.concat([st, pd.DataFrame(rows)], ignore_index=True)

    st["종목명"] = st.apply(
        lambda r: names.get(r["종목코드"]) or r.get("종목명") or "", axis=1)
    st["수량"] = st["종목코드"].map(qty)
    st["편입일"] = pd.to_datetime(st["편입일"])
    _write(table, st)

    평가액 = float(sum(have.values()))
    현금 = max(0.0, float(cash))
    총자본 = 평가액 + 현금
    # upsert입니다(write 아님). write면 한 줄로 덮어써서 지난 총자본이
    # 사라집니다 — 그러면 '얼마나 불었는지'를 계산할 자료가 남지 않습니다.
    # 약정액은 재동기화가 건드리지 않습니다 — 계좌 잔고에서 역산하면
    # 아직 입금 안 한 돈이 사라져 배정액이 쪼그라듭니다.
    prev = load_capital(capital_table)
    # **최종약정액**을 씁니다 — load_capital이 돌려주는 '약정액'은 램프가
    # 적용된 이번 달 값입니다. 그걸 다시 저장하면 다음 달 램프가 그보다
    # 작은 값에서 다시 시작해 목표액에 영영 도달하지 못합니다.
    약정 = float(prev.get("최종약정액") or prev.get("약정액") or 0.0)
    # 램프 설정도 그대로 들고 갑니다 (재동기화가 전환 계획을 지우면 안 됩니다)
    _pr = store.read(capital_table)
    _ramp_day, _ramp_base = pd.NaT, np.nan
    if not _pr.empty and "램프시작일" in _pr.columns:
        _last = _pr.sort_values("기준일").iloc[-1]
        _ramp_day = _last.get("램프시작일", pd.NaT)
        _ramp_base = _last.get("램프시작액", np.nan)
    _upsert(capital_table, pd.DataFrame([{
        "기준일": pd.Timestamp(today), "평가액": 평가액,
        "현금": 현금, "총자본": 총자본, "약정액": 약정,
        "램프시작일": _ramp_day, "램프시작액": _ramp_base}]))

    # 종목별 평가금액도 기록합니다 — 실제 계좌와 맞춰 본 지점입니다.
    _upsert(_hold_log(), pd.DataFrame([
        {"기준일": pd.Timestamp(today),
         "계좌": "alt" if capital_table.endswith("_alt") else "main",
         "종목코드": c, "종목명": names.get(c, ""), "평가금액": float(v),
         "수량": raw_qty.get(c, np.nan)}
        for c, v in raw_have.items()]))

    by = st.groupby("등분")["기준금액"].sum()
    log.info("재동기화 — 보유 %d종목 평가액 %.0f · 현금 %.0f · 총자본 %.0f",
             len(st), 평가액, 현금, 총자본)
    _pend = int((pd.to_numeric(st["기준금액"], errors="coerce") == 0).sum())
    _qty = int(pd.to_numeric(st["수량"], errors="coerce").notna().sum())
    return {"보유종목수": int(len(st) - _pend), "미매수유지": _pend,
            "수량있는종목": _qty, "약정액": 약정,
            "운용기준": max(약정, 총자본),
            "평가액": 평가액, "현금": 현금,
            # 배정액은 운용기준(= max(약정액, 실측))에서 나옵니다. 총자본으로
            # 계산하면 예수금을 미리 안 넣는 계좌에서 배정액이 쪼그라듭니다.
            "총자본": 총자본, "종목당배정액": max(약정, 총자본) / 100,
            "사라진종목": gone, "새로들어온종목": extra,
            "등분별금액": {int(k): round(v) for k, v in by.items()}}
