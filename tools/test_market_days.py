"""주간 주문서 날짜 — 그 주 마지막 거래일에 체결, 주를 넘기지 않음 (2026-12-24)."""
import os
import sys
from datetime import date, datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import market_days as md  # noqa: E402

FAIL = []


def check(ok, msg):
    print(f"[{'OK ' if ok else '실패'}] {msg}")
    if not ok:
        FAIL.append(msg)


T = datetime.fromisoformat
print("[평소 주 — 목요일 저녁 주문서, 금요일 체결]")
check(md.is_order_time(T("2027-01-07T15:40")) and md.trade_day(T("2027-01-07T15:40")) == date(2027, 1, 8),
      "목요일 15:40 → 금요일 체결")
check(not md.is_order_time(T("2027-01-06T15:40")), "수요일은 아님")
check(not md.is_order_time(T("2027-01-08T15:40")), "금요일 장 뒤는 아님 (다음 장은 다음 주 월요일)")
check(md.should_run(T("2027-01-08T03:00")),
      "목요일 실행이 금요일 새벽에 늦게 와도 주문서 날 (GitHub 지연 6~9시간)")
check(not md.is_order_time(T("2027-01-07T15:00")), "목요일 장 마감 전은 아님")

print("\n[금요일 휴장 — 2026-12-25 성탄절]")
check(md.is_order_time(T("2026-12-23T15:40")) and md.trade_day(T("2026-12-23T15:40")) == date(2026, 12, 24),
      "수요일 15:40 → 목요일 체결")
check(md.should_run(T("2026-12-24T00:40")), "수요일 실행이 목요일 새벽에 와도 주문서 날")
check(not md.is_order_time(T("2026-12-24T15:40")), "목요일 저녁 예약은 건너뜀 (다음 장이 다음 주)")
check("12/25(금) 휴장" in md.trade_note(T("2026-12-23T15:40")), md.trade_note(T("2026-12-23T15:40")))

print("\n[목·금 휴장 — 2026-12-31 연말 휴장, 2027-01-01 신정]")
check(md.is_order_time(T("2026-12-29T15:40")) and md.trade_day(T("2026-12-29T15:40")) == date(2026, 12, 30),
      "화요일 15:40 → 수요일 체결")
for t in ("2026-12-28T15:40", "2026-12-30T15:40", "2026-12-31T15:40", "2027-01-01T15:40"):
    check(not md.is_order_time(T(t)), f"{t[:10]}은 아님")
check(md.trade_day(T("2026-12-31T15:40")) == date(2027, 1, 4), "휴장일에 손으로 돌리면 1/4(월) 체결")

print("\n[한 주에 주문서는 한 번]")
for wk in (date(2026, 12, 21), date(2026, 12, 28), date(2027, 1, 4), date(2027, 2, 8),
           date(2027, 9, 13), date(2027, 12, 27)):
    n = sum(md.should_run(datetime.combine(date.fromordinal(wk.toordinal() + i),
                                              datetime.min.time()).replace(hour=15, minute=40))
            for i in range(-3, 7))
    tds = md.week_trading_days(wk)
    check(n == 1 and md.trade_day(datetime.combine(
        md.prev_trading_day(tds[-1]), datetime.min.time()).replace(hour=15, minute=40)) == tds[-1],
          f"{wk:%m/%d} 주: 주문서 {n}번, 체결 {md.label(tds[-1])}")

print("\n[주 중간이 쉬는 주 — 2027 추석 9/14~16]")
check(md.should_run(T("2027-09-13T15:40")) and md.trade_day(T("2027-09-13T15:40")) == date(2027, 9, 17),
      "월요일 15:40 → 금요일 체결")
check(md.should_run(T("2027-09-14T01:00")), "월요일 실행이 화요일 새벽에 늦게 와도 만듦")
check(not any(md.should_run(T(f"2027-09-{d}T15:40")) for d in (14, 15, 16)),
      "휴장일(화·수·목) 15:40 예약은 건너뜀")

print(f"\n{'전체 통과' if not FAIL else f'실패 {len(FAIL)}건'}")
sys.exit(1 if FAIL else 0)
