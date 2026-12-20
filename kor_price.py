# -*- coding: utf-8 -*-
"""네이버 금융 일별 주가 수집 (병렬 + 일괄 저장)."""
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from io import StringIO

import pandas as pd
from dateutil.relativedelta import relativedelta

import config
import http_util
import store

log = logging.getLogger("quant_agent.price")

REFERER = "https://finance.naver.com/"
CHUNK = 400          # 이 종목 수마다 중간 저장 (중단돼도 진행분 보존)


def _fetch_one(ticker: str, fr: str, to: str) -> pd.DataFrame:
    url = (f"https://fchart.stock.naver.com/siseJson.nhn?symbol={ticker}"
           f"&requestType=1&startTime={fr}&endTime={to}&timeframe=day")
    text = http_util.get(url, referer=REFERER).text
    cleaned = text.replace("[", "").replace("]", "").replace('"', "")

    raw = pd.read_csv(StringIO(cleaned))
    price = raw.iloc[:, 0:6].copy()
    price.columns = ["날짜", "시가", "고가", "저가", "종가", "거래량"]
    price = price.dropna()
    price["날짜"] = price["날짜"].astype(str).str.extract(r"(\d+)")
    price["날짜"] = pd.to_datetime(price["날짜"], format="%Y%m%d")
    price["종목코드"] = ticker
    for col in ("시가", "고가", "저가", "종가", "거래량"):
        price[col] = pd.to_numeric(price[col], errors="coerce")
    return price.dropna(subset=["날짜", "종가"])


def _fetch_with_retry(ticker: str, fr: str, to: str):
    try:
        http_util.polite_sleep(config.PRICE_SLEEP)
        df = _fetch_one(ticker, fr, to)
        if df.empty:
            return ticker, None
        return ticker, df
    except Exception as e:
        log.debug("주가 수집 실패 %s: %s", ticker, e)
        return ticker, None


def collect(days: int | None = None, years: int | None = None) -> dict:
    """days 또는 years 중 하나 지정."""
    if days:
        fr = (date.today() + relativedelta(days=-days)).strftime("%Y%m%d")
    elif years:
        fr = (date.today() + relativedelta(years=-years)).strftime("%Y%m%d")
    else:
        raise ValueError("days 또는 years를 지정하세요.")
    to = date.today().strftime("%Y%m%d")

    tickers = store.common_tickers()
    if not tickers:
        raise RuntimeError("kor_ticker가 비어 있습니다. 티커 수집을 먼저 실행하세요.")

    errors, buffer, total_rows = [], [], 0

    with ThreadPoolExecutor(max_workers=config.PRICE_WORKERS) as pool:
        futures = {pool.submit(_fetch_with_retry, t, fr, to): t for t in tickers}
        done = 0
        for fut in as_completed(futures):
            ticker, df = fut.result()
            if df is None:
                errors.append(ticker)
            else:
                buffer.append(df)
            done += 1

            if len(buffer) >= CHUNK:
                total_rows += store.upsert("kor_price", pd.concat(buffer, ignore_index=True))
                buffer = []
                log.info("주가 수집 %d/%d (실패 %d)", done, len(tickers), len(errors))

    if buffer:
        total_rows += store.upsert("kor_price", pd.concat(buffer, ignore_index=True))

    # 무상증자·분할·병합 흔적 고치기 — 일간 실행은 최근 10일만 다시 받는데
    # 네이버는 수정주가라 그 일이 생기면 과거 가격을 통째로 고칩니다. 그래서
    # 받은 10일만 새 기준, 그 앞은 옛 기준으로 남아 하루에 -66%·+400% 같은
    # 가짜 급변이 생깁니다 (2026-12-21 실측: 슈피겐코리아 무상증자 1:2 →
    # 12/4 34,100 → 12/7 11,692, 그 밖에 37종목). 모멘텀이 이걸 진짜 폭락·
    # 폭등으로 읽으니, 가격제한폭을 넘는 변화가 보이면 그 종목만 전체를 다시
    # 받아 한 기준으로 맞춥니다.
    fixed = repair_breaks() if days else {"repaired": [], "still": []}
    kept = store.prune_price("kor_price")

    return {"tickers": len(tickers), "rows": total_rows, "stored_rows": kept,
            "errors": errors,
            "error_rate": round(len(errors) / max(len(tickers), 1), 4),
            "adjust_repaired": fixed["repaired"], "adjust_still": fixed["still"]}


# 하루 가격제한폭은 ±30%입니다. 이걸 넘는 하루 변화는 무상증자·분할·병합의
# 수정주가가 섞인 흔적입니다 (상장 첫날·정리매매처럼 진짜인 것도 드물게 있음).
JUMP_LIMIT = 0.35
BREAK_DAYS = 30        # 최근 이만큼 안의 급변만 봅니다 — 일간 실행이 며칠 밀려도 잡히게
BREAK_MAX = 300        # 한 번에 다시 받는 종목 수 상한


def find_breaks(days: int = BREAK_DAYS, today: date | None = None) -> list[str]:
    """최근 days일 안에 하루 변화가 가격제한폭을 넘는 종목코드."""
    if not store.exists("kor_price"):
        return []
    today = today or date.today()
    since = today + relativedelta(days=-days)
    look = since + relativedelta(days=-10)           # 바로 앞 거래일 종가까지
    df = store.read_sql(f"""
        select 종목코드, 날짜, 종가 from kor_price
        where 날짜 >= TIMESTAMP '{look:%Y-%m-%d}'
        order by 종목코드, 날짜""")
    if df.empty:
        return []
    df["r"] = df.groupby("종목코드")["종가"].pct_change()
    hit = df[(pd.to_datetime(df["날짜"]) >= pd.Timestamp(since))
             & (df["r"].abs() > JUMP_LIMIT)]
    return sorted(hit["종목코드"].astype(str).unique())


def repair_breaks(days: int = BREAK_DAYS, limit: int = BREAK_MAX) -> dict:
    """급변 종목의 주가를 보관 기간 전체로 다시 받아 한 기준(수정주가)으로 맞춥니다."""
    codes = find_breaks(days)[:limit]
    if not codes:
        return {"repaired": [], "still": []}
    fr = (date.today() + relativedelta(years=-config.PRICE_KEEP_YEARS)).strftime("%Y%m%d")
    to = date.today().strftime("%Y%m%d")
    frames = []
    with ThreadPoolExecutor(max_workers=config.PRICE_WORKERS) as pool:
        for fut in as_completed([pool.submit(_fetch_with_retry, c, fr, to) for c in codes]):
            _, df = fut.result()
            if df is not None:
                frames.append(df)
    if frames:
        store.upsert("kor_price", pd.concat(frames, ignore_index=True))
    still = sorted(set(find_breaks(days)) & set(codes))
    repaired = [c for c in codes if c not in still]
    log.info("수정주가 맞춤: %d종목 다시 받음 (그대로 남은 급변 %d — 상장 첫날·정리매매 등)",
             len(repaired), len(still))
    return {"repaired": repaired, "still": still}


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print({k: v for k, v in collect(days=config.DAILY_PRICE_DAYS).items() if k != "errors"})
