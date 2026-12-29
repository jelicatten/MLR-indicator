#!/usr/bin/env python3
"""Uppdatera MLR-datan för den fristående MLR-hemsidan.

Hämtar de 9 breddsymbolerna bakom MLR plus $COMPQ, SPY och QQQ från
StockCharts publika "Historical Price Data"-endpoint (ingen inloggning):
    https://stockcharts.com/quotebrain/pastdata?ticker=$NAA200R&start=YYYYMMDD&barwidth=D&out=text

StockCharts ligger bakom CloudFront som ibland svarar med tom 404 till vanliga
HTTP-klienter. Därför används curl_cffi med impersonate="chrome" (webbläsarlik
TLS-fingeravtryck). Skicka INTE med egen User-Agent, då svarar CloudFront 404.

Beräknar MLR = snittet av de 9, samt SMA10/20/21/50, och skriver
data/mlr_dashboard_data.json (samma format som den befintliga dashboarden).

Bara avslutade sessioner används: staplar efter senaste avslutade
USA-session (dagens stapel före 16:30 New York-tid) tas bort.

Om symbolerna har olika senaste datum (t.ex. hi-lo-symbolerna som
StockCharts ibland uppdaterar senare) används det senaste datum som ALLA
symboler har. Är det gemensamma datumet mer än 3 handelsdagar äldre än
senaste avslutade session avslutas körningen med felkod.

Avslutar med felkod (och skriver INTE över befintlig data) om någon symbol
saknas, om historiken blivit kortare eller om senaste stängning är orimligt
gammal. Är datan redan publicerad för senaste gemensamma datum skrivs
ingen ny fil (omkörningar gör ingenting).

Användning:
    python scripts/update_mlr.py                 # uppdaterar data/mlr_dashboard_data.json
    python scripts/update_mlr.py --out /tmp/x.json  # skriv någon annanstans (test)
    python scripts/update_mlr.py --start 20220101
"""
import argparse
import datetime as dt
import json
import os
import sys
import time
from zoneinfo import ZoneInfo

from curl_cffi import requests as browser_requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import us_session  # noqa: E402

SYMBOLS = [
    "$NAA200R", "$SPXA200R", "$NYA200R",
    "$BPCOMPQ", "$BPSPX", "$BPNYA",
    "$NAHILO", "$SPXHILO", "$NYHILO",
]
IDX = ["$COMPQ", "SPY", "QQQ"]
KEY = {"$COMPQ": "COMPQ", "SPY": "SPY", "QQQ": "QQQ"}
URL = "https://stockcharts.com/quotebrain/pastdata"
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT = os.path.normpath(os.path.join(HERE, "..", "data", "mlr_dashboard_data.json"))
NY = ZoneInfo("America/New_York")
MAX_AGE_DAYS = 6  # långhelger (t.ex. jul/nyår + helg) ger som mest ~4 dagar
MAX_LAG_TRADING_DAYS = 3  # gemensamt datum får vara högst så här många handelsdagar efter senaste avslutade session


def fail(msg, code=2):
    print("FEL: " + msg, file=sys.stderr)
    sys.exit(code)


def fetch_symbol(session, symbol, start, retries=4):
    """Return dict {date: close} for one symbol."""
    params = {"ticker": symbol, "start": start, "barwidth": "D", "out": "text"}
    last_err = None
    for attempt in range(retries):
        try:
            r = session.get(URL, params=params, timeout=30)
            r.raise_for_status()
            ctype = r.headers.get("content-type") or ""
            if "text/plain" not in ctype:
                raise RuntimeError(f"oväntad content-type {ctype!r}")
            lines = r.text.splitlines()
            if not lines or not lines[0].startswith(symbol):
                raise RuntimeError(f"oväntat svar: {r.text[:120]!r}")
            out = {}
            for line in lines:
                parts = line.split()
                # t.ex. "Thu 12-24-2026  24.900  26.813  24.900  26.699  0"
                if len(parts) == 7 and parts[0] in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"):
                    d = dt.datetime.strptime(parts[1], "%m-%d-%Y").date()
                    out[d] = float(parts[5])  # Close
            if not out:
                raise RuntimeError("inga datarader kunde läsas")
            return out
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"{symbol}: misslyckades efter {retries} försök: {last_err}")


def sma(vals, n):
    out = [None] * len(vals)
    for i in range(n - 1, len(vals)):
        out[i] = sum(vals[i - n + 1:i + 1]) / n
    return out


def rnd(x, k=4):
    return None if x is None else round(x, k)


def expected_latest(now_ny):
    """Senaste vardag vars stängning rimligen ska finnas (efter ~18:00 New York-tid)."""
    d = now_ny.date()
    if now_ny.hour < 18:
        d -= dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="20220101")
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--allow-older", action="store_true", help="tillåt att senaste datum går bakåt")
    a = ap.parse_args()

    session = browser_requests.Session(impersonate="chrome")
    data, errors = {}, []
    for sym in SYMBOLS + IDX:
        try:
            data[sym] = fetch_symbol(session, sym, a.start)
            print(f"  {sym:<10} {len(data[sym]):>5} dagar, senast {max(data[sym]).isoformat()}")
        except Exception as e:  # noqa: BLE001
            errors.append(str(e))
    if errors:
        fail("kunde inte hämta alla symboler från StockCharts:\n  " + "\n  ".join(errors))

    now_ny = dt.datetime.now(NY)
    cutoff = us_session.last_allowed_date(now_ny)
    for sym in list(data):
        incomplete = sorted(d for d in data[sym] if d > cutoff)
        if incomplete:
            print(f"  {sym:<10} tar bort ej avslutad stapel: " + ", ".join(d.isoformat() for d in incomplete)
                  + f" (kl. {now_ny:%H:%M} New York)")
            data[sym] = {d: v for d, v in data[sym].items() if d <= cutoff}
        if not data[sym]:
            fail(f"{sym}: inga avslutade staplar kvar efter filtrering")

    last_dates = {k: max(v) for k, v in data.items()}
    if len(set(last_dates.values())) != 1:
        print("OBS: symbolerna har olika senaste datum (någon symbol är försenad) – använder senaste datum "
              "som alla symboler har: " + json.dumps({k: v.isoformat() for k, v in last_dates.items()}))

    common = sorted(set.intersection(*(set(v) for v in data.values())))
    union = sorted(set.union(*(set(v) for v in data.values())))
    dropped = [d for d in union if d not in set(common)]
    if len(common) < 60:
        fail(f"bara {len(common)} gemensamma handelsdagar, för lite för MA50", 3)

    latest = common[-1]
    age = (now_ny.date() - latest).days
    if age > MAX_AGE_DAYS:
        fail(f"senaste gemensamma stängning {latest.isoformat()} är {age} dagar gammal – datan verkar inaktuell", 4)
    exp = us_session.last_completed_session(now_ny)
    lag = us_session.trading_days_between(latest, exp)
    if latest < exp:
        print(f"OBS: senaste gemensamma stängning {latest.isoformat()} är tidigare än senaste avslutade "
              f"session {exp.isoformat()} ({lag} handelsdagar efter).")
    if lag > MAX_LAG_TRADING_DAYS:
        fail(f"senaste gemensamma stängning {latest.isoformat()} är {lag} handelsdagar efter senaste "
             f"avslutade session {exp.isoformat()} – datan verkar inaktuell", 4)

    prev = None
    if os.path.exists(a.out):
        try:
            with open(a.out) as f:
                prev = json.load(f)
        except Exception:  # noqa: BLE001
            prev = None
    if prev and not a.allow_older:
        prev_latest = prev.get("latest_close")
        if prev_latest and latest.isoformat() < prev_latest:
            print(f"Ny data slutar {latest.isoformat()} men befintlig data slutar {prev_latest} "
                  "(någon symbol släpar efter). Behåller befintlig data.")
            return
        prev_days = prev.get("common_days") or len(prev.get("rows", []))
        if prev_days and len(common) < prev_days - 5:
            fail(f"ny data har {len(common)} dagar men befintlig har {prev_days}; historiken verkar trunkerad", 6)

    mlr = [sum(data[s][d] for s in SYMBOLS) / len(SYMBOLS) for d in common]
    ser = {"MLR": mlr}
    for t in IDX:
        ser[KEY[t]] = [data[t][d] for d in common]
    ma10 = {k: sma(v, 10) for k, v in ser.items()}
    ma20 = {k: sma(v, 20) for k, v in ser.items()}
    ma21 = {k: sma(v, 21) for k, v in ser.items()}
    ma50 = {k: sma(v, 50) for k, v in ser.items()}

    rows = []
    for i, d in enumerate(common):
        r = {"date": d.isoformat()}
        for sym in SYMBOLS:
            r[sym] = round(data[sym][d], 4)
        for k in ["MLR", "COMPQ", "SPY", "QQQ"]:
            r[k] = round(ser[k][i], 4)
            r[k + "_MA10"] = rnd(ma10[k][i])
            if k != "MLR":
                r[k + "_MA20"] = rnd(ma20[k][i])
                r[k + "_MA21"] = rnd(ma21[k][i])
                r[k + "_MA50"] = rnd(ma50[k][i])
        for k in ["COMPQ", "SPY", "QQQ"]:
            r[k + "_and_MLR_above_MA10"] = None if ma10[k][i] is None else (
                ser[k][i] > ma10[k][i] and mlr[i] > ma10["MLR"][i])
        rows.append(r)

    out = {
        "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "source": "StockCharts quotebrain/pastdata (daily closes)",
        "latest_close": latest.isoformat(),
        "fetch_start": a.start,
        "symbols": SYMBOLS,
        "indices": IDX,
        "common_days": len(common),
        "range": [common[0].isoformat(), common[-1].isoformat()],
        "dropped_dates_missing_somewhere": [d.isoformat() for d in dropped],
        "rows": rows,
    }
    if prev:
        same = (prev.get("latest_close") == out["latest_close"]
                and prev.get("rows") == out["rows"]
                and prev.get("dropped_dates_missing_somewhere") == out["dropped_dates_missing_somewhere"])
        if same:
            last = rows[-1]
            print(f"Redan publicerad: {a.out} innehåller redan senaste avslutade data t.o.m. {latest.isoformat()} "
                  f"(MLR {last['MLR']:.2f}). Ingen ändring.")
            return

    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    tmp = a.out + ".tmp"
    with open(tmp, "w") as f:
        json.dump(out, f, indent=1)
    os.replace(tmp, a.out)

    last = rows[-1]
    print(f"OK: skrev {a.out}")
    print(f"Senaste stängning {latest.isoformat()}  MLR {last['MLR']:.2f}  MLR MA10 {last['MLR_MA10']:.2f}  "
          f"Nasdaq {last['COMPQ']:.2f}  ({len(common)} dagar {common[0]} .. {common[-1]})")


if __name__ == "__main__":
    main()
