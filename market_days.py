"""한국장 거래일 — 주간 주문서를 언제 만들고 언제 체결하는지.

규칙 (2026-12-24 결정): **주를 넘기지 않고 그 주 마지막 거래일에 체결**합니다.
주문서는 그 전 거래일 장 마감 뒤에 만듭니다.

    평소            목요일 15:40 주문서 → 금요일 체결
    금요일 휴장     수요일 15:40 주문서 → 목요일 체결   (2026-12-25 성탄절)
    목·금 휴장      화요일 15:40 주문서 → 수요일 체결   (2026-12-31·2027-01-01)

예약 실행은 평일마다 깨어나 '오늘이 주문서 날인가'만 보고 아니면 바로 끝납니다.
판단은 실행 시각이 아니라 **마지막으로 끝난 장** 기준입니다. GitHub가 예약
실행을 6~9시간(한 번은 24시간) 늦게 보내므로, 수요일 15:40 실행이 목요일 새벽에
와도 '수요일 장 뒤'로 봐야 합니다:

    마지막으로 끝난 장 = 오늘이 거래일이고 15:30이 지났으면 오늘, 아니면 그 전 거래일
    다음 장            = 그다음 거래일 (= 이 주문서로 체결하는 날)
    주문서 날          ⇔ 다음 장이 그 주(ISO 주)의 마지막 거래일

휴장일은 config.KRX_HOLIDAYS. 빠진 날이 있으면 예전처럼 '다음 주 첫 거래일 체결'로
돌아갈 뿐 사고는 나지 않습니다. 해마다 12월 KRX 공지로 다음 해를 넣으세요.

표준 라이브러리와 config만 씁니다 — 워크플로가 패키지 설치 전에 부릅니다.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date, datetime, time, timedelta, timezone

import config

KST = timezone(timedelta(hours=9))
CLOSE = time(15, 30)
WD = "월화수목금토일"


def now_kst() -> datetime:
    return datetime.now(KST).replace(tzinfo=None)


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d.isoformat() not in config.KRX_HOLIDAYS


def next_trading_day(d: date) -> date:
    x = d + timedelta(days=1)
    while not is_trading_day(x):
        x += timedelta(days=1)
    return x


def prev_trading_day(d: date) -> date:
    x = d - timedelta(days=1)
    while not is_trading_day(x):
        x -= timedelta(days=1)
    return x


def week_trading_days(d: date) -> list[date]:
    mon = d - timedelta(days=d.weekday())
    return [x for x in (mon + timedelta(days=i) for i in range(5)) if is_trading_day(x)]


def last_session(at: datetime) -> date:
    """at 시점에 마지막으로 끝난 장."""
    d = at.date()
    if is_trading_day(d) and at.time() >= CLOSE:
        return d
    return prev_trading_day(d)


def trade_day(at: datetime | None = None) -> date:
    """at에 만든 주문서를 체결할 날 (마지막으로 끝난 장의 다음 거래일)."""
    return next_trading_day(last_session(at or now_kst()))


def is_order_time(at: datetime | None = None) -> bool:
    """지금 만든 주문서가 그 주 마지막 거래일에 체결되는가."""
    t = trade_day(at)
    return t == week_trading_days(t)[-1]


def should_run(at: datetime | None = None) -> bool:
    """예약 실행이 주문서를 만들지.

    주문서 날 장 마감 뒤에 제때 온 실행, 또는 늦게 와서 **다음 날 장 마감 전**에
    닿은 실행만. 휴장일 15:40 예약(2027 추석 9/14~16처럼 주 중간이 쉬는 주)은
    '마지막 장'이 같아 is_order_time이 참이지만, 이미 주문서가 나간 뒤라 거릅니다.
    """
    at = at or now_kst()
    if not is_order_time(at):
        return False
    return at.date() == last_session(at) or at.time() < CLOSE


def label(d: date) -> str:
    return f"{d:%m/%d}({WD[d.weekday()]})"


def trade_note(at: datetime | None = None) -> str:
    """주문서에 적을 체결일 문구."""
    t = trade_day(at)
    days = week_trading_days(t)
    shut = [x for x in (t + timedelta(days=i) for i in range(1, 5 - t.weekday()))
            if x.weekday() < 5 and not is_trading_day(x)]
    txt = label(t)
    if t == days[-1] and shut:
        txt += f" — {', '.join(label(x) for x in shut)} 휴장이라 이날 체결"
    elif t != days[-1]:
        txt += f" (이번 주 마지막 거래일은 {label(days[-1])})"
    return txt


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="오늘 주간 주문서를 만들 날인지")
    ap.add_argument("--gate", action="store_true",
                    help="GITHUB_OUTPUT에 go=true/false를 씁니다")
    ap.add_argument("--at", help="시각 지정 (예: 2026-12-23T15:40) — 점검용")
    a = ap.parse_args(argv)
    at = datetime.fromisoformat(a.at) if a.at else now_kst()

    t = trade_day(at)
    last = week_trading_days(t)[-1]
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    if a.gate and event and event != "schedule":
        go, why = True, f"손으로 실행 — 요일과 상관없이 만듭니다 (체결 {trade_note(at)})"
    elif should_run(at):
        go, why = True, f"주문서 날 — 체결 {trade_note(at)}"
    elif is_order_time(at):
        go, why = False, (f"이번 주 주문서는 {label(last_session(at))} 장 마감 뒤에 "
                          f"나갔습니다 (체결 {label(t)}) — 휴장일 예약은 건너뜀")
    else:
        go, why = False, (f"주문서 날이 아닙니다 — 다음 장 {label(t)}은 그 주 마지막 "
                          f"거래일({label(last)})이 아닙니다")
    print(f"[{at:%Y-%m-%d %H:%M} KST] {why}")
    if a.gate:
        out = os.environ.get("GITHUB_OUTPUT")
        if out:
            with open(out, "a", encoding="utf-8") as f:
                f.write(f"go={'true' if go else 'false'}\n")
        print(f"::notice title=주간 주문서 {'만듦' if go else '건너뜀'}::{why}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
