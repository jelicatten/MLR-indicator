#!/usr/bin/env python3
"""Uppdatera de kortsiktiga signalerna för MLR-hemsidans flik "Kortsiktiga signaler".

Tre signaler (dagliga kurser från Yahoo Finance via yfinance):
  * SPY RSI(3)  – Wilders RSI med längd 3 på SPY (samma som TradingView ta.rsi(close, 3)
                  och som rsi_alert.py i KattensKlur_SPYRSI-3-20). Signal när < 20.
  * NDFD        – andel (%) av Nasdaq 100-aktierna som stänger över sitt 5-dagars SMA.
                  Signal när < 15 %.
  * S5FD        – andel (%) av S&P 500-aktierna som stänger över sitt 5-dagars SMA
                  (Alex Desjardins "SPY > 5dma", TQQQ Oversold). Signal när < 20 %.

Kurser: justerad stängning (Adj Close, utdelnings- och splitjusterad), samma som
yfinance standard och som de tidigare NDFD/S5FD-beräkningarna. SPY-kursen som visas
är den faktiska stängningskursen (Close).

Körning:
  python scripts/update_short_term.py            # inkrementell uppdatering (1 mån data)
  python scripts/update_short_term.py --seed     # bygg om hela historiken från 2024-06-01
  python scripts/update_short_term.py --no-notify

Notiser (skickas varje vardagskväll, även när ingen signal löst ut):
  * ntfy-push om NTFY_TOPIC är satt.
  * E-post via Gmail om GMAIL_ADDRESS och GMAIL_APP_PASSWORD är satta
    (mottagare ALERT_EMAIL_TO, annars GMAIL_ADDRESS). Mejlet samlar både de
    kortsiktiga signalerna och MLR-indikatorn (senaste bekräftade stängning
    från data/mlr_dashboard_data.json, med Fredriks köpsignal beräknad med
    samma logik som index.html).

  python scripts/update_short_term.py --preview   # skriv ut ämne, klartext och HTML utan att skicka
  Saknade hemligheter hoppas över utan fel.

Bara avslutade sessioner: dagens stapel används först efter 16:30 New York-tid.
GitHub startar schemalagda körningar ofta flera timmar för sent, därför har
workflowen flera scheman från kvällen till nästa morgon. Dubblettskydd:
data/notification_state.json sparar för vilken handelsdag kvällsmejlet och
ntfy-notisen har skickats. Extra körningar samma handelsdag (eller på en
börshelgdag, då senaste avslutade handelsdag redan är skickad) gör ingenting.
Misslyckas en av kanalerna skickas bara den om vid nästa körning.
"""
import argparse
import datetime as dt
import json
import os
import smtplib
import sys
import time
from email.message import EmailMessage
from email.utils import formataddr
from zoneinfo import ZoneInfo

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, ".."))
DATA_PATH = os.path.join(ROOT, "data", "short_term_signals.json")
STATE_PATH = os.path.join(ROOT, "data", "notification_state.json")
NDX_PATH = os.path.join(ROOT, "data", "ndx100_tickers.json")
SPX_PATH = os.path.join(ROOT, "data", "sp500_tickers.json")

sys.path.insert(0, HERE)
import us_session  # noqa: E402

NY = ZoneInfo("America/New_York")
STO = ZoneInfo("Europe/Stockholm")
SITE = "https://jelicatten.github.io/MLR-indicator/#short-term"

RULES = {"spy_rsi3": 20.0, "ndfd": 15.0, "s5fd": 20.0}
NAMES = {"spy_rsi3": "SPY RSI(3)", "ndfd": "NDFD", "s5fd": "S5FD"}
SEED_START = "2024-06-01"
HISTORY_START = "2025-01-02"
KEEP_HISTORY = 800  # handelsdagar som sparas (drygt 3 år)
MIN_COVERAGE = 0.80  # minst så stor andel av listan måste ha giltig 5-dagars SMA

MON = ["jan", "feb", "mar", "apr", "maj", "jun", "jul", "aug", "sep", "okt", "nov", "dec"]
WD = ["måndag", "tisdag", "onsdag", "torsdag", "fredag", "lördag", "söndag"]


def log(msg):
    print(msg, flush=True)


def fail(msg, code=2):
    print("FEL: " + msg, file=sys.stderr, flush=True)
    sys.exit(code)


def sv_num(v, d=1):
    if v is None:
        return "–"
    return f"{v:.{d}f}".replace(".", ",")


def sv_date(iso, weekday=False):
    d = dt.date.fromisoformat(iso)
    s = f"{d.day} {MON[d.month - 1]} {d.year}"
    return f"{WD[d.weekday()]} {s}" if weekday else s


def sv_short(iso):
    d = dt.date.fromisoformat(iso)
    return f"{d.day} {MON[d.month - 1]}"


# ---------------------------------------------------------------- data
def load_tickers(path):
    with open(path, encoding="utf-8") as f:
        return list(json.load(f)["tickers"])


def download_yf(tickers, seed, period="1mo"):
    """Hämta med yfinance. Returnerar (adj, close) som DataFrames, eller None."""
    import yfinance as yf

    kwargs = dict(auto_adjust=False, progress=False, threads=True, group_by="column")
    if seed:
        kwargs["start"] = SEED_START
    else:
        kwargs["period"] = period
    try:
        df = yf.download(sorted(set(tickers)), **kwargs)
    except Exception as e:
        log(f"yfinance misslyckades: {e}")
        return None
    if df is None or df.empty:
        return None
    return field(df, "Adj Close"), field(df, "Close")


def chart_one(session, ticker, seed, period):
    """Reservväg: Yahoo Finances publika chart-endpoint (samma kurser som yfinance)."""
    if seed:
        p1 = int(pd.Timestamp(SEED_START, tz="UTC").timestamp())
        q = f"period1={p1}&period2={int(time.time()) + 86400}"
    else:
        q = f"range={period}"
    url = f"https://query2.finance.yahoo.com/v8/finance/chart/{ticker}?{q}&interval=1d&events=div%2Csplit"
    for attempt in range(3):
        try:
            r = session.get(url, timeout=25)
            if r.status_code == 404:
                return ticker, None, None
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}")
            res = (r.json().get("chart") or {}).get("result") or []
            if not res or not res[0].get("timestamp"):
                return ticker, None, None
            res = res[0]
            idx = (pd.to_datetime(res["timestamp"], unit="s", utc=True)
                   .tz_convert("America/New_York").tz_localize(None).normalize())
            close = pd.Series(res["indicators"]["quote"][0].get("close"), index=idx, dtype="float64")
            adjl = (res["indicators"].get("adjclose") or [{}])[0].get("adjclose")
            adj = pd.Series(adjl, index=idx, dtype="float64") if adjl is not None else close.copy()
            return ticker, adj, close
        except Exception:
            time.sleep(1.5 * (attempt + 1))
    return ticker, None, None


def download_chart(tickers, seed, period="1mo"):
    from concurrent.futures import ThreadPoolExecutor
    from curl_cffi import requests as cr

    session = cr.Session(impersonate="chrome")
    tickers = sorted(set(tickers))
    adjs, closes = {}, {}
    with ThreadPoolExecutor(8) as ex:
        for t, a, c in ex.map(lambda t: chart_one(session, t, seed, period), tickers):
            if a is not None:
                adjs[t] = a[~a.index.duplicated(keep="last")]
                closes[t] = c[~c.index.duplicated(keep="last")]
    if not adjs:
        return None
    return pd.DataFrame(adjs).sort_index(), pd.DataFrame(closes).sort_index()


def download(tickers, seed, period="1mo"):
    """Returnerar (Adj Close, Close) som DataFrames med datum som index.

    Försöker först med yfinance. Om yfinance är blockerat eller strypt (t.ex.
    HTTP 429) eller om många symboler saknas, hämtas samma kurser från Yahoo
    Finances chart-endpoint i stället."""
    tickers = sorted(set(tickers))
    best = None
    for attempt in range(2):
        got = download_yf(tickers, seed, period)
        if got is not None:
            adj, close = got
            have = [t for t in tickers if t in adj.columns and adj[t].notna().any()]
            if len(have) >= 0.95 * len(tickers):
                log(f"yfinance: {len(have)}/{len(tickers)} symboler.")
                return adj, close
            log(f"yfinance gav bara {len(have)}/{len(tickers)} symboler.")
            best = (adj, close, len(have))
        if attempt == 0:
            time.sleep(8)
    log("Hämtar kurser via Yahoo Finances chart-endpoint i stället.")
    got = download_chart(tickers, seed, period)
    if got is not None:
        adj, close = got
        have = [t for t in tickers if t in adj.columns and adj[t].notna().any()]
        log(f"chart-endpoint: {len(have)}/{len(tickers)} symboler.")
        if best is None or have >= best[2]:
            # Slå ihop: fyll luckor i yfinance-svaret med chart-svaret.
            if best is not None:
                adj = adj.combine_first(best[0])
                close = close.combine_first(best[1])
            return adj, close
    if best is not None:
        return best[0], best[1]
    fail("kunde inte hämta kurser från Yahoo Finance")


def field(df, name):
    if isinstance(df.columns, pd.MultiIndex):
        if name in df.columns.get_level_values(0):
            out = df[name].copy()
        else:
            out = df.xs(name, axis=1, level=1).copy()
    else:
        out = df[[name]].copy()
    out.index = pd.to_datetime(out.index).tz_localize(None).normalize()
    out = out[~out.index.duplicated(keep="last")].sort_index()
    return out.astype(float)


def drop_unfinished_today(adj, close):
    """Ta bort staplar som hör till en session som inte är avslutad (dagens stapel före 16:30 ET)."""
    now = dt.datetime.now(NY)
    cutoff = pd.Timestamp(us_session.last_allowed_date(now))
    if len(adj.index) and adj.index.max() > cutoff:
        bad = [d.date().isoformat() for d in adj.index if d > cutoff]
        log(f"Tar bort ej avslutad stapel {', '.join(bad)} (klockan är {now:%H:%M} i New York).")
        adj = adj[adj.index <= cutoff]
        close = close[close.index <= cutoff]
    return adj, close


def wilder_rsi(closes, length=3):
    delta = closes.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / length, min_periods=length, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / length, min_periods=length, adjust=False).mean()
    rsi = 100 - 100 / (1 + avg_gain / avg_loss)
    rsi = rsi.where(avg_loss != 0, 100.0)
    return rsi


def breadth(prices, tickers):
    cols = [t for t in tickers if t in prices.columns]
    m = prices[cols]
    sma5 = m.rolling(5, min_periods=5).mean()
    valid = sma5.notna() & m.notna()
    n = valid.sum(axis=1)
    above = ((m > sma5) & valid).sum(axis=1)
    pct = (above / n.where(n > 0) * 100).where(n > 0)
    return pct, n, above


def r2(v, d=2):
    if v is None or pd.isna(v):
        return None
    return round(float(v), d)


def triggers_for(row):
    out = []
    for k in ("spy_rsi3", "ndfd", "s5fd"):
        v = row.get(k)
        if v is not None and v < RULES[k]:
            out.append(k)
    return out


def compute(seed):
    ndx = load_tickers(NDX_PATH)
    spx = load_tickers(SPX_PATH)
    t0 = time.time()
    # Aktielistorna: 1 månad räcker för 5-dagars SMA. SPY hämtas för 1 år så att
    # Wilders RSI(3) får lång uppvärmning och blir samma som en lång historik.
    adj, close = download(ndx + spx, seed)
    spy_adj_s, spy_close_s = download(["SPY"], seed, period="1y")
    log(f"Kurser hämtade på {time.time() - t0:.1f} s.")
    if "SPY" in spy_adj_s.columns:
        full = adj.index.union(spy_adj_s.index).sort_values()
        adj = adj.reindex(full)
        close = close.reindex(full)
        adj["SPY"] = spy_adj_s["SPY"].reindex(full)
        close["SPY"] = spy_close_s["SPY"].reindex(full)
    # Om Adj Close saknas för någon symbol, använd Close.
    for c in adj.columns:
        if adj[c].notna().sum() == 0 and c in close.columns:
            adj[c] = close[c]
    adj, close = drop_unfinished_today(adj, close)
    if "SPY" not in adj.columns or adj["SPY"].dropna().empty:
        fail("SPY saknas i nedladdningen")

    spy_adj = adj["SPY"].dropna()
    rsi = wilder_rsi(spy_adj, 3)
    ndfd, ndfd_n, ndfd_above = breadth(adj, ndx)
    s5fd, s5fd_n, s5fd_above = breadth(adj, spx)

    # Bara dagar då SPY handlades.
    idx = spy_adj.index
    rows = []
    for d in idx:
        rows.append({
            "date": d.date().isoformat(),
            "spy_close": r2(close["SPY"].get(d)),
            "spy_rsi3": r2(rsi.get(d)),
            "ndfd": r2(ndfd.get(d)),
            "s5fd": r2(s5fd.get(d)),
            "ndfd_n": int(ndfd_n.get(d, 0)),
            "s5fd_n": int(s5fd_n.get(d, 0)),
            "ndfd_above": int(ndfd_above.get(d, 0)),
            "s5fd_above": int(s5fd_above.get(d, 0)),
        })
    missing_nd = [t for t in ndx if t not in adj.columns or adj[t].dropna().empty]
    missing_sp = [t for t in spx if t not in adj.columns or adj[t].dropna().empty]
    if missing_nd:
        log("NDX-symboler utan data: " + ", ".join(missing_nd))
    if missing_sp:
        log("S&P 500-symboler utan data: " + ", ".join(missing_sp))
    return rows, len(ndx), len(spx), idx


def merge(existing, rows, seed, warmup_days=10):
    hist = {}
    if existing and not seed:
        for r in existing.get("history", []):
            hist[r["date"]] = r
    if seed or not hist:
        for r in rows:
            if r["date"] >= HISTORY_START:
                hist[r["date"]] = r
    else:
        # Uppdatera bara dagar som ligger en bit in i den nedladdade perioden,
        # så att RSI(3) och 5-dagars SMA har hunnit värmas upp ordentligt.
        dates = [r["date"] for r in rows]
        # Bara dagar där aktielistorna har kurser (1 månad bakåt) och som ligger
        # efter uppvärmningen av 5-dagars SMA.
        bd = [r["date"] for r in rows if r["ndfd"] is not None and r["s5fd"] is not None]
        usable = set(bd[warmup_days:]) if len(bd) > warmup_days else set(bd[-1:])
        last_stored = max(hist)
        for r in rows:
            if r["ndfd"] is None or r["s5fd"] is None:
                continue
            if r["date"] in usable or r["date"] > last_stored:
                if r["date"] >= HISTORY_START:
                    hist[r["date"]] = r
    out = [hist[k] for k in sorted(hist)]
    return out[-KEEP_HISTORY:]


def build_json(history, ndx_total, spx_total):
    last = history[-1]
    latest = {
        "date": last["date"],
        "spy_close": last["spy_close"],
        "spy_rsi3": last["spy_rsi3"],
        "ndfd": last["ndfd"],
        "s5fd": last["s5fd"],
        "ndfd_n": last["ndfd_n"],
        "s5fd_n": last["s5fd_n"],
        "ndfd_above": last.get("ndfd_above"),
        "s5fd_above": last.get("s5fd_above"),
        "triggers": triggers_for(last),
    }
    return {
        "updated_at_utc": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "source": "Yahoo Finance dagliga kurser (justerad stängning)",
        "rules": {
            "spy_rsi3": {"name": "SPY RSI(3)", "trigger_below": RULES["spy_rsi3"]},
            "ndfd": {"name": "NDFD", "description": "Andel Nasdaq 100-aktier över 5-dagars SMA", "trigger_below": RULES["ndfd"], "members": ndx_total},
            "s5fd": {"name": "S5FD", "description": "Andel S&P 500-aktier över 5-dagars SMA", "trigger_below": RULES["s5fd"], "members": spx_total},
        },
        "latest": latest,
        "history": history,
    }


# ---------------------------------------------------------------- MLR-indikatorn
MLR_PATH = os.path.join(ROOT, "data", "mlr_dashboard_data.json")
SITE_MLR = "https://jelicatten.github.io/MLR-indicator/#mlr"
SITE_SHORT = SITE


def _num(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else f


def mlr_signals(rows, idx="COMPQ"):
    """Fredriks köpsignaler, exakt samma logik som signalsFor(idx) i index.html.

    Laddat läge när indexets MA10 faller under MA50. Signal första dagen både
    index och MLR stänger över sin MA10, om MLR varit under sin MA10 i rekylen
    och MLR varit under 40. Medan MA10 ligger under MA50 efter en signal krävs
    att MLR varit under sin MA10 minst 3 handelsdagar i rad.
    Returnerar {radindex: lägsta MLR i rekylen}.
    """
    out = {}
    armed, fired, prev = False, False, False
    run, max_run, min_m = 0, 0, float("inf")
    for i, r in enumerate(rows):
        m10, m50, mm, mlr = r["ma10"], r["ma50"], r["mlr_ma10"], r["mlr"]
        if m10 is None or mm is None:
            continue
        if m50 is not None:
            if m10 < m50:
                armed = True
            else:
                fired = False
        if mlr is not None and mlr < mm:
            run += 1
            max_run = max(max_run, run)
        else:
            run = 0
        if mlr is not None:
            min_m = min(min_m, mlr)
        px = r["px"]
        both = px is not None and px > m10 and mlr is not None and mlr > mm
        if both and not prev and armed and max_run >= (3 if fired else 1) and min_m < 40:
            out[i] = min_m
            fired = True
        if both:
            armed, max_run, min_m = False, 0, float("inf")
        prev = both
    return out


def load_mlr(path=MLR_PATH, idx="COMPQ"):
    """Läs senaste bekräftade MLR-stängning. Returnerar None om data saknas eller är trasig."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        rows = []
        for r in data["rows"]:
            rows.append({
                "date": r["date"],
                "mlr": _num(r.get("MLR")),
                "mlr_ma10": _num(r.get("MLR_MA10")),
                "px": _num(r.get(idx)),
                "ma10": _num(r.get(f"{idx}_MA10")),
                "ma50": _num(r.get(f"{idx}_MA50")),
            })
        if not rows:
            return None
    except Exception as e:
        log(f"MLR: kunde inte läsa {path} ({type(e).__name__}: {e}) – mejlet skickas utan MLR-delen.")
        return None
    sigs = mlr_signals(rows, idx)
    last = len(rows) - 1
    L = rows[last]
    prev_sigs = [i for i in sigs if i < last]
    return {
        "date": L["date"],
        "mlr": L["mlr"],
        "mlr_ma10": L["mlr_ma10"],
        "compq": L["px"],
        "compq_ma10": L["ma10"],
        "compq_ma50": L["ma50"],
        "buy": last in sigs,
        "buy_min": sigs.get(last),
        "last_signal_date": rows[prev_sigs[-1]]["date"] if prev_sigs else None,
        "loaded": L["ma10"] is not None and L["ma50"] is not None and L["ma10"] < L["ma50"],
        "mlr_above": L["mlr"] is not None and L["mlr_ma10"] is not None and L["mlr"] > L["mlr_ma10"],
        "compq_above": L["px"] is not None and L["ma10"] is not None and L["px"] > L["ma10"],
    }


def mlr_zone(v):
    if v is None:
        return None
    if v < 10:
        return "drömzon (< 10)"
    if v < 20:
        return "köpzon (< 20)"
    return None


def mlr_status_text(m):
    """Kort statustext för MLR när ingen köpsignal finns på senaste stängning."""
    parts = ["Laddat läge: Nasdaq MA10 under MA50" if m["loaded"] else "Inte laddat läge: Nasdaq MA10 över MA50"]
    if m["mlr_above"] and m["compq_above"]:
        parts.append("både MLR och Nasdaq över sina MA10")
    elif m["compq_above"]:
        parts.append("Nasdaq över MA10, MLR under MA10")
    elif m["mlr_above"]:
        parts.append("MLR över MA10, Nasdaq under MA10")
    else:
        parts.append("både MLR och Nasdaq under sina MA10")
    z = mlr_zone(m["mlr"])
    if z:
        parts.append("MLR i " + z)
    if m["last_signal_date"]:
        parts.append("senaste köpsignal " + sv_date(m["last_signal_date"]))
    return " · ".join(parts)


def mlr_buy_label(m):
    s = "▲ Fredriks köpsignal"
    if m["buy_min"] is not None and m["buy_min"] < 20:
        s += " (MLR < 10 i rekylen)" if m["buy_min"] < 10 else " (MLR < 20 i rekylen)"
    return s


# ---------------------------------------------------------------- notiser
def market_state_note(latest_date):
    now = dt.datetime.now(NY)
    if latest_date == now.date().isoformat() and (now.hour, now.minute) < (16, 0):
        return "före stängning"
    return "stängning"


def _esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def compose(latest, mlr=None):
    """Bygg ämne, ntfy-text och mejltext (klartext). mlr = resultat från load_mlr() eller None."""
    trig = latest["triggers"]
    names = [NAMES[k] for k in trig]
    mlr_buy = bool(mlr and mlr["buy"])
    date_s = sv_date(latest["date"])
    state = market_state_note(latest["date"])
    st_vals = (f"SPY RSI(3) {sv_num(latest['spy_rsi3'], 0)} · "
               f"NDFD {sv_num(latest['ndfd'], 0)}% · S5FD {sv_num(latest['s5fd'], 0)}%")
    mlr_val = f"MLR {sv_num(mlr['mlr'])}" if mlr else "MLR –"
    pre = " (före stängning, ca 15:35 ET)" if state == "före stängning" else ""
    head = (f"{'Senaste kurs' if state == 'före stängning' else 'Stängning'} "
            f"{sv_date(latest['date'], weekday=True)}{pre}")

    def mark(k):
        return "SIGNAL" if k in trig else "ingen signal"

    # ---- ntfy (kompakt, som tidigare + en MLR-rad)
    lines = [head, ""]
    lines.append(f"SPY RSI(3): {sv_num(latest['spy_rsi3'])}  (signal < 20) – " + ("⚠ SIGNAL" if "spy_rsi3" in trig else "ingen signal"))
    lines.append(f"NDFD (Nasdaq 100 > 5SMA): {sv_num(latest['ndfd'])} %  (signal < 15 %) – " + ("⚠ SIGNAL" if "ndfd" in trig else "ingen signal"))
    lines.append(f"S5FD (S&P 500 > 5SMA): {sv_num(latest['s5fd'])} %  (signal < 20 %) – " + ("⚠ SIGNAL" if "s5fd" in trig else "ingen signal"))
    lines.append(f"SPY: {sv_num(latest['spy_close'], 2)} USD")
    lines.append("")
    lines.append(("Köpsignal: " + ", ".join(names) + " under sin gräns.") if trig
                 else "Ingen av de tre signalerna är utlöst.")
    if mlr:
        if mlr_buy:
            lines.append(f"MLR: {sv_num(mlr['mlr'])} – ▲ MLR-köpsignal {sv_short(mlr['date'])}")
        else:
            lines.append(f"MLR: {sv_num(mlr['mlr'])} ({sv_short(mlr['date'])}, ingen köpsignal)")
    lines.append(SITE)
    body = "\n".join(lines)

    # ---- ämnesrad
    if trig or mlr_buy:
        if mlr_buy and not trig:
            subject = f"🚨 SIGNAL: MLR-köpsignal ({sv_short(mlr['date'])}) · {st_vals}"
        elif trig and not mlr_buy:
            subject = "🚨 KÖPSIGNAL: " + " / ".join(names) + f" ({sv_short(latest['date'])}) · {mlr_val}"
        else:
            subject = ("🚨 SIGNAL: MLR-köpsignal + " + " / ".join(names) + f" ({sv_short(latest['date'])}) · "
                       + " · ".join(f"{NAMES[k]} {sv_num(latest[k], 0)}{'%' if k != 'spy_rsi3' else ''}"
                                   for k in ("spy_rsi3", "ndfd", "s5fd") if k not in trig))
            if mlr["date"] != latest["date"]:
                subject += f" · MLR {sv_short(mlr['date'])}"
    else:
        subject = f"Kvällsstatus ({sv_short(latest['date'])}): {mlr_val} · {st_vals}"

    # ---- ntfy-rubrik (som tidigare för kortsiktiga; MLR-köpsignal läggs till)
    if trig:
        title = "KÖPSIGNAL: " + " / ".join(names) + (" + MLR-köpsignal" if mlr_buy else "")
    elif mlr_buy:
        title = f"MLR-KÖPSIGNAL ({sv_short(mlr['date'])})"
    else:
        title = f"Kvällsstatus: Ingen signal ({latest['date']})"

    # ---- mejl, klartext
    e = ["KVÄLLSRAPPORT – MLR-INDIKATORN OCH KORTSIKTIGA SIGNALER", ""]
    e.append("KORTSIKTIGA SIGNALER (kvällens siffror)")
    e.append(head)
    e.append(f"- SPY RSI(3): {sv_num(latest['spy_rsi3'])}  (signal < 20) – {mark('spy_rsi3')}"
             f"  · SPY-stängning {sv_num(latest['spy_close'], 2)} USD")
    e.append(f"- NDFD (Nasdaq 100 > 5SMA): {sv_num(latest['ndfd'])} %  (signal < 15 %) – {mark('ndfd')}")
    e.append(f"- S5FD (S&P 500 > 5SMA): {sv_num(latest['s5fd'])} %  (signal < 20 %) – {mark('s5fd')}")
    e.append(("Köpsignal: " + ", ".join(names) + " under sin gräns.") if trig
             else "Ingen av de tre kortsiktiga signalerna är utlöst.")
    e.append("")
    e.append("MLR-INDIKATORN (senaste bekräftade stängning från StockCharts)")
    if mlr:
        e.append(f"Senaste MLR-stängning: {sv_date(mlr['date'], weekday=True)}")
        if mlr_buy:
            extra = f" Lägsta MLR i rekylen: {sv_num(mlr['buy_min'])}." if mlr["buy_min"] is not None else ""
            e.append(f">>> {mlr_buy_label(mlr).upper()} TRIGGADE {sv_date(mlr['date']).upper()} <<<{extra}")
        else:
            e.append("Ingen MLR-köpsignal på senaste stängning. Status: " + mlr_status_text(mlr) + ".")
        e.append(f"- MLR: {sv_num(mlr['mlr'])}  · MLR MA10: {sv_num(mlr['mlr_ma10'])}"
                 f"  (MLR {'över' if mlr['mlr_above'] else 'under'} sin MA10)")
        z = mlr_zone(mlr["mlr"])
        e.append(f"- MLR-zon: {z if z else 'över 20 (varken köpzon < 20 eller drömzon < 10)'}")
        e.append(f"- Nasdaq ($COMPQ): {sv_num(mlr['compq'], 2)}  · MA10: {sv_num(mlr['compq_ma10'], 2)}"
                 f"  · MA50: {sv_num(mlr['compq_ma50'], 2)}")
        e.append(f"  Nasdaq {'över' if mlr['compq_above'] else 'under'} MA10 · Nasdaq MA10 "
                 f"{'under' if mlr['loaded'] else 'över'} MA50 ({'laddat läge' if mlr['loaded'] else 'inte laddat läge'})")
        if mlr["date"] != latest["date"]:
            e.append("Obs: StockCharts uppdaterar MLR efter börsstängning, så MLR-delen visar senaste bekräftade stängning.")
    else:
        e.append("MLR-data kunde inte läsas just nu (data/mlr_dashboard_data.json saknas eller är ofullständig).")
    e.append("")
    e.append(f"MLR-indikatorn: {SITE_MLR}")
    e.append(f"Kortsiktiga signaler: {SITE_SHORT}")
    email_body = "\n".join(e)

    return {"triggered": bool(trig) or mlr_buy, "short_triggered": bool(trig), "mlr_buy": mlr_buy,
            "title": title, "subject": subject, "body": body, "email_body": email_body,
            "date_s": date_s, "state": state, "mlr": mlr}


def html_email(latest, msg):
    trig = latest["triggers"]
    mlr = msg.get("mlr")
    mlr_buy = bool(mlr and mlr["buy"])
    td = "padding:9px 10px;border-bottom:1px solid #e5e7eb;vertical-align:middle"
    pill_on = ('<span style="display:inline-block;background:#16a34a;color:#fff;border-radius:999px;'
               'padding:2px 10px;font-weight:600;font-size:12px;white-space:nowrap">▲ SIGNAL</span>')
    pill_off = ('<span style="display:inline-block;background:#eef1f5;color:#475569;border-radius:999px;'
                'padding:2px 10px;font-size:12px;white-space:nowrap">Ingen signal</span>')

    def row(k, label, rule, unit, extra=""):
        on = k in trig
        bg = "background:#f3fbf5;" if on else ""
        return (f'<tr style="{bg}"><td style="{td}"><b>{label}</b>'
                f'<div style="color:#6b7280;font-size:12px">{extra}</div></td>'
                f'<td style="{td};text-align:right;font-size:18px;white-space:nowrap"><b>{sv_num(latest[k])}{unit}</b></td>'
                f'<td style="{td};color:#6b7280;white-space:nowrap">{rule}</td>'
                f'<td style="{td}">{pill_on if on else pill_off}</td></tr>')

    if trig:
        st_banner = ('<div style="background:#e8f6ec;border:1px solid #86d9a0;color:#14532d;padding:12px 14px;'
                     'border-radius:10px;font-size:16px"><b>▲ Köpsignal:</b> '
                     + ", ".join(NAMES[k] for k in trig) + " under sin gräns.</div>")
    else:
        st_banner = ('<div style="background:#f1f5f9;border:1px solid #e2e8f0;color:#334155;padding:12px 14px;'
                     'border-radius:10px">Ingen av de tre kortsiktiga signalerna är utlöst i kväll.</div>')
    when = "före stängning" if msg["state"] == "före stängning" else "stängning"

    if mlr:
        if mlr_buy:
            deep = mlr["buy_min"] is not None and mlr["buy_min"] < 20
            col = "#14532d" if deep else "#16a34a"
            extra = (f'<div style="font-weight:400;font-size:13px;margin-top:3px">Lägsta MLR i rekylen: {sv_num(mlr["buy_min"])}</div>'
                     if mlr["buy_min"] is not None else "")
            mlr_banner = (f'<div style="background:{col};color:#fff;padding:14px 16px;border-radius:10px;font-size:18px">'
                          f'<b>{_esc(mlr_buy_label(mlr))} triggade {_esc(sv_date(mlr["date"]))}</b>{extra}</div>')
        else:
            mlr_banner = ('<div style="background:#f1f5f9;border:1px solid #e2e8f0;color:#334155;padding:12px 14px;'
                          'border-radius:10px"><b>Ingen MLR-köpsignal på senaste stängning.</b>'
                          f'<div style="font-size:13px;margin-top:3px">{_esc(mlr_status_text(mlr))}</div></div>')
        z = mlr_zone(mlr["mlr"])
        zone_txt = z.replace("<", "&lt;") if z else "över 20 – varken köpzon (&lt; 20) eller drömzon (&lt; 10)"
        mv = mlr["mlr"]
        zone_short = "–" if mv is None else "&lt; 10" if mv < 10 else "&lt; 20" if mv < 20 else "&gt; 20"
        kv = "padding:7px 10px;border-bottom:1px solid #e5e7eb"
        mlr_rows = (
            f'<tr><td style="{kv};color:#6b7280">MLR</td><td style="{kv};text-align:right;font-size:18px"><b>{sv_num(mv)}</b></td>'
            f'<td style="{kv};color:#6b7280">MA10 {sv_num(mlr["mlr_ma10"])} · MLR {"över" if mlr["mlr_above"] else "under"} sin MA10</td></tr>'
            f'<tr><td style="{kv};color:#6b7280">MLR-zon</td><td style="{kv};text-align:right">{zone_short}</td>'
            f'<td style="{kv};color:#6b7280">{zone_txt}</td></tr>'
            f'<tr><td style="{kv};color:#6b7280">Nasdaq ($COMPQ)</td><td style="{kv};text-align:right;font-size:18px"><b>{sv_num(mlr["compq"], 2)}</b></td>'
            f'<td style="{kv};color:#6b7280">{"över" if mlr["compq_above"] else "under"} MA10</td></tr>'
            f'<tr><td style="{kv};color:#6b7280">Nasdaq MA10</td><td style="{kv};text-align:right">{sv_num(mlr["compq_ma10"], 2)}</td>'
            f'<td style="{kv};color:#6b7280">MA10 {"under" if mlr["loaded"] else "över"} MA50 · {"laddat läge" if mlr["loaded"] else "inte laddat läge"}</td></tr>'
            f'<tr><td style="{kv};color:#6b7280">Nasdaq MA50</td><td style="{kv};text-align:right">{sv_num(mlr["compq_ma50"], 2)}</td><td style="{kv}"></td></tr>'
        )
        note = ""
        if mlr["date"] != latest["date"]:
            note = ('<p style="margin:8px 0 0;color:#6b7280;font-size:12px">StockCharts uppdaterar MLR efter börsstängning, '
                    'så MLR-delen visar senaste bekräftade stängning.</p>')
        mlr_html = f'''<h3 style="margin:26px 0 4px;font-size:18px">MLR-indikatorn</h3>
<p style="margin:0 0 12px;color:#6b7280">Senaste bekräftade stängning från StockCharts: {_esc(sv_date(mlr["date"], weekday=True))}</p>
{mlr_banner}
<table style="border-collapse:collapse;width:100%;margin-top:12px;font-size:14px">
{mlr_rows}
</table>
{note}'''
    else:
        mlr_html = '''<h3 style="margin:26px 0 4px;font-size:18px">MLR-indikatorn</h3>
<div style="background:#fdf3e3;color:#9a5b06;padding:12px 14px;border-radius:10px">MLR-data kunde inte läsas just nu.</div>'''

    btn = ("display:inline-block;padding:8px 14px;border-radius:6px;text-decoration:none;font-weight:600;font-size:14px;"
           "border:1px solid #d1d5db;margin:4px 6px 4px 0")
    return f'''<!DOCTYPE html>
<html lang="sv"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f6f7f9">
<div style="font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;color:#1f2328;max-width:640px;margin:0 auto;padding:16px 10px">
<div style="background:#ffffff;border:1px solid #e5e7eb;border-radius:12px;padding:20px 18px">
<h2 style="margin:0 0 4px;font-size:21px">Kvällsrapport</h2>
<p style="margin:0 0 18px;color:#6b7280">MLR-indikatorn och kortsiktiga signaler</p>

<h3 style="margin:0 0 4px;font-size:18px">Kortsiktiga signaler</h3>
<p style="margin:0 0 12px;color:#6b7280">Kvällens siffror · {_esc(sv_date(latest["date"], weekday=True))} · {when} · SPY {sv_num(latest["spy_close"], 2)} USD</p>
{st_banner}
<table style="border-collapse:collapse;width:100%;margin-top:12px;font-size:14px">
<tr style="color:#6b7280;font-size:12px;background:#fafafa"><th align="left" style="padding:6px 10px">Signal</th><th align="right" style="padding:6px 10px">Värde</th><th align="left" style="padding:6px 10px">Regel</th><th align="left" style="padding:6px 10px">Status</th></tr>
{row("spy_rsi3", "SPY RSI(3)", "&lt; 20", "", "Wilders RSI(3) på SPY · SPY " + sv_num(latest["spy_close"], 2) + " USD")}
{row("ndfd", "NDFD", "&lt; 15 %", " %", "Andel Nasdaq 100-aktier över 5-dagars SMA")}
{row("s5fd", "S5FD", "&lt; 20 %", " %", "Andel S&amp;P 500-aktier över 5-dagars SMA")}
</table>

{mlr_html}

<div style="margin-top:22px;border-top:1px solid #e5e7eb;padding-top:14px">
<a href="{SITE_MLR}" style="{btn};background:#1f5fbf;color:#fff;border-color:#1f5fbf">MLR-indikatorn</a>
<a href="{SITE_SHORT}" style="{btn};background:#fff;color:#1f5fbf">Kortsiktiga signaler</a>
<div style="color:#6b7280;font-size:12px;margin-top:6px">{SITE_MLR}<br>{SITE_SHORT}</div>
</div>
</div>
</div>
</body></html>'''


def send_ntfy(latest, msg):
    topic = (os.environ.get("NTFY_TOPIC") or "").strip()
    if not topic:
        log("ntfy: NTFY_TOPIC är inte satt – hoppar över mobilnotisen.")
        return "skipped"
    import requests
    headers = {
        "Title": msg["title"].encode("utf-8"),
        "Priority": "urgent" if msg["triggered"] else "default",
        "Tags": "rotating_light,chart_with_downwards_trend" if msg["triggered"] else "bar_chart",
        "Click": SITE_MLR if msg.get("mlr_buy") and not msg.get("short_triggered") else SITE,
    }
    try:
        r = requests.post(f"https://ntfy.sh/{topic}", data=msg["body"].encode("utf-8"), headers=headers, timeout=20)
        if r.ok:
            log("ntfy: mobilnotis skickad.")
            return "sent"
        log(f"ntfy: kunde inte skicka (HTTP {r.status_code}).")
        return "failed"
    except Exception as e:
        log(f"ntfy: kunde inte skicka ({e}).")
        return "failed"


def send_email(latest, msg):
    addr = (os.environ.get("GMAIL_ADDRESS") or "").strip()
    pw = (os.environ.get("GMAIL_APP_PASSWORD") or "").replace(" ", "").strip()
    to = (os.environ.get("ALERT_EMAIL_TO") or "").strip() or addr
    if not addr or not pw:
        log("E-post: GMAIL_ADDRESS eller GMAIL_APP_PASSWORD är inte satt – hoppar över mejlet.")
        return "skipped"
    m = EmailMessage()
    m["Subject"] = msg["subject"]
    m["From"] = formataddr(("MLR-indikatorn", addr))
    m["To"] = to
    m.set_content(msg.get("email_body") or msg["body"])
    m.add_alternative(html_email(latest, msg), subtype="html")
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(addr, pw)
            s.send_message(m)
        log("E-post: mejl skickat.")
        return "sent"
    except Exception as e:
        log(f"E-post: kunde inte skicka ({type(e).__name__}).")
        return "failed"


# ---------------------------------------------------------------- main
def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            st = json.load(f)
        return st if isinstance(st, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as e:
        log(f"Kunde inte läsa {STATE_PATH} ({e}); behandlar som att inget skickats.")
        return {}


def save_state(st):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(tmp, STATE_PATH)


# ---------------------------------------------------------------- Weekly TFM 10 % (SPY)
# Dave Landrys TFM 10% System på SPY:s veckostaplar (måndag–fredag), samma regler som
# står på SPY-fliken (TradingView-indikatorn "Trend Following Moron TFM 10% System"):
#   * sma50w = 50-veckors SMA av veckostängningar, hi50w = högsta veckostängning på 50 veckor.
#   * KÖP (→ INNE): två veckostaplar i rad med low > sma50w (Landry Light) OCH
#     veckostängning >= 0,90 × hi50w.
# Weekly Lånad TFM följer TradingView-indikatorn "Trend Following Moron TFM 10% System"
# av starshiptrade (L4daR2rg, version 10.0) exakt, med standardinställningarna
# (SMA, procentmetod, 50 veckor, 10 %):
#   * lowest_low_2 = ta.lowest(low, 2): både denna och föregående veckas low > DENNA veckas sma50w.
#   * Rå köpvillkor: close >= 0,90 × hi50w OCH low > sma50w OCH lowest_low_2 > sma50w.
#   * Rå säljvillkor: om sma50w < 0,90 × hi50w: close < sma50w OCH close <= 0,90 × hi50w,
#     annars: close < sma50w.
#   * Flaggor (var, börjar false): rå köpvillkor sätter buy_condition_occurred = true,
#     rå säljvillkor sätter sell_condition_occurred = true.
#   * Köp-signal (→ INNE): rå köpvillkor OCH sell_condition_occurred; då sätts
#     sell_condition_occurred = false.
#   * Sälj-signal (→ UTE): rå säljvillkor OCH buy_condition_occurred; då sätts
#     buy_condition_occurred = false.
#   * Läget börjar UTE.
# Weekly Original Landry TFM behåller sina egna regler (oförändrade).
# Bara avslutade veckor räknas. Kurser: faktiska (icke utdelningsjusterade) OHLC.
TFM_YEARS = 8
# Lånad TFM: flaggorna i Pine-skriptet beror på hela historiken. Med 8 år (från dec 2018)
# missas säljvillkoret hösten 2018, och läget blir fel 2019–feb 2020. Från 1993 blir det
# samma historik som TradingView-grafen.
TFM_LANAD_START = "1993-01-01"
NYSE_FRIDAY_HOLIDAYS = {  # fredagar då NYSE är stängt
    "2024-03-29", "2025-04-18", "2026-04-03", "2026-12-25", "2027-01-01", "2027-03-26",
}
NYSE_EARLY_CLOSE = {  # dagar då NYSE stänger 13:00 ET
    "2024-07-03", "2024-11-29", "2024-12-24",
    "2025-07-03", "2025-11-28", "2025-12-24",
    "2026-11-27", "2026-12-24",
    "2027-11-26",
}


def _spy_ohlc_daily(start=None):
    """Dagliga SPY-kurser (High, Low, Close) för TFM_YEARS år. yfinance först, chart-endpoint som reserv."""
    start = start or (dt.datetime.now(NY).date() - dt.timedelta(days=365 * TFM_YEARS + 10)).isoformat()
    try:
        import yfinance as yf
        df = yf.download("SPY", start=start, auto_adjust=False, progress=False)
        if df is not None and not df.empty:
            out = pd.DataFrame({k: field(df, k)["SPY"] if isinstance(df.columns, pd.MultiIndex) else field(df, k).iloc[:, 0]
                                for k in ("High", "Low", "Close")})
            out = out.dropna(subset=["Close"])
            if len(out) > 300:
                return out
        log("yfinance gav inga SPY OHLC-kurser för TFM.")
    except Exception as e:
        log(f"yfinance misslyckades för TFM: {e}")
    from curl_cffi import requests as cr
    session = cr.Session(impersonate="chrome")
    p1 = int(pd.Timestamp(start, tz="UTC").timestamp())
    url = (f"https://query2.finance.yahoo.com/v8/finance/chart/SPY?period1={p1}"
           f"&period2={int(time.time()) + 86400}&interval=1d&events=div%2Csplit")
    for attempt in range(3):
        try:
            r = session.get(url, timeout=25)
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}")
            res = r.json()["chart"]["result"][0]
            idx = (pd.to_datetime(res["timestamp"], unit="s", utc=True)
                   .tz_convert("America/New_York").tz_localize(None).normalize())
            q = res["indicators"]["quote"][0]
            out = pd.DataFrame({"High": q["high"], "Low": q["low"], "Close": q["close"]}, index=idx, dtype="float64")
            out = out[~out.index.duplicated(keep="last")].sort_index().dropna(subset=["Close"])
            if len(out) > 300:
                return out
        except Exception as e:
            log(f"chart-endpoint misslyckades för TFM ({e}).")
            time.sleep(2 * (attempt + 1))
    raise RuntimeError("kunde inte hämta SPY OHLC för TFM")


def _session_closed(day, now):
    """Har den amerikanska sessionen 'day' stängt?"""
    today = now.date()
    if day < today:
        return True
    if day > today or now.weekday() >= 5:
        return day < today
    return us_session.today_bar_complete(now)


def compute_tfm_weekly(now=None, original=False):
    now = now or dt.datetime.now(NY)
    if original:
        d = _spy_ohlc_daily()
    else:
        try:
            d = _spy_ohlc_daily(TFM_LANAD_START)
        except TypeError:
            # Äldre testattrapper tar inga argument: använd då deras data som den är.
            d = _spy_ohlc_daily()
    # Ta bort dagens rad om sessionen inte har stängt (kvällskörningen sker 15:35 ET).
    if len(d) and not _session_closed(d.index[-1].date(), now):
        log(f"TFM: hoppar över dagens ej stängda rad {d.index[-1].date()}.")
        d = d.iloc[:-1]
    wk = d.index.to_period("W-FRI")
    g = d.groupby(wk)
    w = pd.DataFrame({
        "high": g["High"].max(),
        "low": g["Low"].min(),
        "close": g["Close"].last(),
        "last_day": d.index.to_series().groupby(wk).last(),
    })
    # Är sista veckan avslutad?
    last_period = w.index[-1]
    friday = last_period.end_time.normalize().date()
    last_day = w["last_day"].iloc[-1].date()
    today = now.date()
    if last_day == friday:
        complete = _session_closed(friday, now)
    elif friday < today:
        complete = True  # fredagen var helgdag (t.ex. juldagen) – veckan slutade tidigare
    elif friday == today:
        # Fredag utan fredagsrad: avslutad bara om fredagen är en känd börshelgdag
        # och veckans sista handelsdag har stängt.
        complete = (friday.isoformat() in NYSE_FRIDAY_HOLIDAYS and last_day >= friday - dt.timedelta(days=1)
                    and _session_closed(last_day, now))
    else:
        # Fredagen ligger framåt i tiden: veckan är ändå avslutad om fredagen är en
        # känd börshelgdag (t.ex. juldagen) och veckans sista handelsdag har stängt.
        complete = (friday.isoformat() in NYSE_FRIDAY_HOLIDAYS and last_day >= friday - dt.timedelta(days=1)
                    and _session_closed(last_day, now))
    dropped_week = None
    if not complete:
        dropped_week = last_day.isoformat()
        w = w.iloc[:-1]
    if len(w) < 60:
        raise RuntimeError(f"för få veckor för TFM ({len(w)})")

    w["sma50"] = w["close"].rolling(50, min_periods=50).mean()
    w["hi50"] = w["close"].rolling(50, min_periods=50).max()
    w["ll"] = w["low"] > w["sma50"]
    w["buy"] = w["ll"] & w["ll"].shift(1, fill_value=False).astype(bool) & (w["close"] >= 0.90 * w["hi50"])
    if original:
        w["buy"] = w["ll"] & w["ll"].shift(1, fill_value=False).astype(bool) & (w["close"] >= 0.90 * w["hi50"])
        # Dave Landrys originalregler: sälj bara när båda villkoren gäller.
        w["sell"] = (w["close"] <= w["hi50"] * (1 - 0.10)) & (w["close"] < w["sma50"])
    else:
        # starshiptrade v10.0: lowest_low_2 = ta.lowest(low, 2), jämfört med denna veckas SMA.
        w["low2"] = w["low"].rolling(2, min_periods=2).min()
        lvl = 0.90 * w["hi50"]
        w["raw_buy"] = (w["close"] >= lvl) & w["ll"] & (w["low2"] > w["sma50"])
        w["raw_sell"] = ((w["sma50"] < lvl) & (w["close"] < w["sma50"]) & (w["close"] <= lvl)) | (
            (w["sma50"] >= lvl) & (w["close"] < w["sma50"]))
        w["raw_buy"] = w["raw_buy"].fillna(False).astype(bool)
        w["raw_sell"] = w["raw_sell"].fillna(False).astype(bool)
        w["buy"] = False
        w["sell"] = False

    state = None
    switches = []
    states = []
    in_position = False
    buy_occurred = False   # buy_condition_occurred_weekly
    sell_occurred = False  # sell_condition_occurred_weekly
    lanad_pos = False
    for _, r in w.iterrows():
        if original:
            # Samma tillståndsmaskin som Pine-skriptet: börja ute, köp/sälj bara vid omslag.
            buy_signal = bool(r["buy"]) and not in_position
            sell_signal = bool(r["sell"]) and in_position
            if buy_signal:
                in_position = True
                switches.append({"date": r["last_day"].date().isoformat(), "from": "OUT", "to": "IN"})
            if sell_signal:
                in_position = False
                switches.append({"date": r["last_day"].date().isoformat(), "from": "IN", "to": "OUT"})
            if pd.isna(r["sma50"]):
                states.append(None)
                continue
            state = "IN" if in_position else "OUT"
            states.append(state)
            continue
        # Lånad: samma ordning som Pine-skriptet. Signalerna läser flaggorna från
        # föregående vecka, sedan uppdateras flaggorna av råvillkoren, sedan av signalerna.
        raw_buy = bool(r["raw_buy"])
        raw_sell = bool(r["raw_sell"])
        buy_signal = raw_buy and sell_occurred
        sell_signal = raw_sell and buy_occurred
        if raw_buy:
            buy_occurred = True
        if raw_sell:
            sell_occurred = True
        if buy_signal:
            sell_occurred = False
        if sell_signal:
            buy_occurred = False
        prev_pos = lanad_pos
        if buy_signal:
            lanad_pos = True
        if sell_signal:
            lanad_pos = False
        if lanad_pos != prev_pos:
            switches.append({"date": r["last_day"].date().isoformat(),
                             "from": "IN" if prev_pos else "OUT", "to": "IN" if lanad_pos else "OUT"})
        w.at[_, "buy"] = buy_signal
        w.at[_, "sell"] = sell_signal
        if pd.isna(r["sma50"]):
            states.append(None)
            continue
        state = "IN" if lanad_pos else "OUT"
        states.append(state)
    w["state"] = states
    if state is None:
        raise RuntimeError("TFM-läget kunde inte bestämmas")

    last = w.iloc[-1]
    prev = w.iloc[-2]
    hi_win = w.iloc[-50:]
    hi_row = hi_win.loc[hi_win["close"].idxmax()]
    end = last["last_day"].date()
    fri = w.index[-1].end_time.normalize().date()
    series = []
    for per, r in w.iloc[-60:].iterrows():
        series.append({
            "week_end": r["last_day"].date().isoformat(),
            "low": r2(r["low"]), "close": r2(r["close"]),
            "sma50w": r2(r["sma50"]), "hi50w": r2(r["hi50"]),
            "landry_light": bool(r["ll"]), "buy": bool(r["buy"]), "sell": bool(r["sell"]),
            "state": r["state"],
        })
    return {
        "strategy": ("Weekly Original Landry TFM (1,50×), veckostängning på SPY" if original
                     else "TFM 10 % (1,50×), veckostängning på SPY"),
        "source": "Yahoo Finance dagliga SPY-kurser (OHLC, ej utdelningsjusterade), sammanslagna till veckor måndag–fredag",
        "week_end": end.isoformat(),
        "week_friday": fri.isoformat(),
        "week_ended_early": end != fri,
        "weekly_close": r2(last["close"]),
        "weekly_low": r2(last["low"]),
        "sma50w": r2(last["sma50"]),
        "hi50w": r2(last["hi50"]),
        "hi50w_week_end": hi_row["last_day"].date().isoformat(),
        "level_minus10": r2(0.90 * last["hi50"]),
        "pct_vs_sma50w": r2((last["close"] / last["sma50"] - 1) * 100),
        "pct_from_hi50w": r2((last["close"] / last["hi50"] - 1) * 100),
        "within_10pct": bool(last["close"] >= 0.90 * last["hi50"]),
        "landry_light": bool(last["ll"]),
        "prev_landry_light": bool(prev["ll"]),
        "buy_signal": bool(last["buy"]),
        "sell_signal": bool(last["sell"]),
        "state": state,
        "last_switch": switches[-1] if switches else None,
        "switches_since_2019": [s for s in switches if s["date"] >= "2019-01-01"],
        "weeks_used": int(len(w)),
        "first_week_end": w["last_day"].iloc[0].date().isoformat(),
        "incomplete_week_skipped": dropped_week,
        "recent_weeks": series,
    }


def compute_tfm_original_weekly(now=None):
    """Weekly Original Landry TFM: samma veckostaplar och avslutade veckor som compute_tfm_weekly."""
    return compute_tfm_weekly(now=now, original=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", action="store_true", help="bygg om hela historiken")
    ap.add_argument("--no-notify", action="store_true", help="skicka inga notiser")
    ap.add_argument("--out", default=DATA_PATH)
    ap.add_argument("--preview", action="store_true",
                    help="visa mejlet för sparad data (ämne, klartext, HTML) utan att hämta eller skicka något")
    ap.add_argument("--preview-html", default=None, help="sökväg dit --preview skriver HTML-versionen")
    args = ap.parse_args()

    if args.preview:
        with open(args.out, encoding="utf-8") as f:
            L = json.load(f)["latest"]
        msg = compose(L, load_mlr())
        print("ÄMNE: " + msg["subject"])
        print("NTFY-RUBRIK: " + msg["title"])
        print("--- NTFY ---\n" + msg["body"])
        print("--- MEJL, KLARTEXT ---\n" + msg["email_body"])
        if args.preview_html:
            with open(args.preview_html, "w", encoding="utf-8") as f:
                f.write(html_email(L, msg))
            print("--- HTML skriven till " + args.preview_html)
        return 0

    existing = None
    if os.path.exists(args.out):
        try:
            with open(args.out, encoding="utf-8") as f:
                existing = json.load(f)
        except Exception as e:
            log(f"Kunde inte läsa befintlig {args.out} ({e}); bygger om historiken.")

    rows, ndx_total, spx_total, idx = compute(args.seed or not existing)
    history = merge(existing, rows, args.seed or not existing)
    if not history:
        fail("ingen historik kunde beräknas")
    last = history[-1]
    if last["spy_rsi3"] is None or last["ndfd"] is None or last["s5fd"] is None or last["spy_close"] is None:
        fail(f"senaste dagen {last['date']} saknar värden: {last}")
    if last["ndfd_n"] < MIN_COVERAGE * ndx_total or last["s5fd_n"] < MIN_COVERAGE * spx_total:
        fail(f"för få aktier med data senaste dagen (NDFD {last['ndfd_n']}/{ndx_total}, S5FD {last['s5fd_n']}/{spx_total})")
    if existing and existing.get("history") and not args.seed:
        prev_last = existing["history"][-1]["date"]
        if last["date"] < prev_last:
            fail(f"ny data slutar {last['date']} men sparad data slutar {prev_last}")
    age = (dt.datetime.now(NY).date() - dt.date.fromisoformat(last["date"])).days
    if age > 6:
        fail(f"senaste handelsdag {last['date']} är {age} dagar gammal")

    out = build_json(history, ndx_total, spx_total)
    # Weekly TFM 10 % för SPY-fliken. Ett fel här får inte stoppa kvällens signaler:
    # då behålls föregående sparade TFM-sammanfattning.
    try:
        out["spy_tfm_weekly"] = compute_tfm_weekly()
        t = out["spy_tfm_weekly"]
        log(f"Weekly TFM: vecka t.o.m. {t['week_end']}: stängning {t['weekly_close']} · 50v SMA {t['sma50w']} · "
            f"50v högsta {t['hi50w']} · läge {t['state']} · senaste omslag {t['last_switch']}")
    except Exception as e:
        log(f"Weekly TFM kunde inte beräknas ({e}).")
        if existing and existing.get("spy_tfm_weekly"):
            out["spy_tfm_weekly"] = existing["spy_tfm_weekly"]
            log("Behåller tidigare sparad spy_tfm_weekly.")
    try:
        out["spy_tfm_original_weekly"] = compute_tfm_original_weekly()
        t = out["spy_tfm_original_weekly"]
        log(f"Weekly Original Landry TFM: vecka t.o.m. {t['week_end']}: stängning {t['weekly_close']} · "
            f"50v SMA {t['sma50w']} · 50v högsta {t['hi50w']} · läge {t['state']} · senaste omslag {t['last_switch']}")
    except Exception as e:
        log(f"Weekly Original Landry TFM kunde inte beräknas ({e}).")
        if existing and existing.get("spy_tfm_original_weekly"):
            out["spy_tfm_original_weekly"] = existing["spy_tfm_original_weekly"]
            log("Behåller tidigare sparad spy_tfm_original_weekly.")
    unchanged = False
    if existing:
        def strip(d):
            return {k: v for k, v in d.items() if k != "updated_at_utc"}
        unchanged = strip(existing) == strip(out)
    if unchanged:
        out = existing  # omkörning utan ny data: behåll filen och tidsstämpeln oförändrade
    else:
        tmp = args.out + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
            f.write("\n")
        os.replace(tmp, args.out)

    L = out["latest"]
    log(f"Senaste dag {L['date']}: SPY {L['spy_close']} · SPY RSI(3) {L['spy_rsi3']} · "
        f"NDFD {L['ndfd']} % ({L['ndfd_n']}/{ndx_total}) · S5FD {L['s5fd']} % ({L['s5fd_n']}/{spx_total}) · "
        f"signaler: {', '.join(L['triggers']) or 'inga'}")
    log(f"Historik: {len(history)} dagar, {history[0]['date']} – {history[-1]['date']}. {'Oförändrad' if unchanged else 'Skrev'} {args.out}.")

    if args.no_notify:
        log("Notiser avstängda (--no-notify).")
        return 0

    session = L["date"]
    state = load_state()
    ev = dict(state.get("short_term_evening") or {})
    done_session = ev.get("session")
    if done_session and done_session > session:
        log(f"Kvällsnotiser är redan skickade för en senare handelsdag ({done_session}). Skickar inget.")
        return 0
    if done_session == session and ev.get("email_done") and ev.get("ntfy_done"):
        log(f"Kvällsmejl och ntfy för handelsdagen {session} är redan skickade – omkörning, skickar inget igen.")
        return 0
    retry_email = not (done_session == session and ev.get("email_done"))
    retry_ntfy = not (done_session == session and ev.get("ntfy_done"))
    if done_session != session:
        ev = {"session": session}

    mlr = load_mlr()
    if mlr:
        log(f"MLR senaste stängning {mlr['date']}: MLR {mlr['mlr']} · MA10 {mlr['mlr_ma10']} · "
            f"köpsignal: {'JA' if mlr['buy'] else 'nej'}")
    msg = compose(L, mlr)
    log("Ämne: " + msg["subject"])
    failed = False
    if retry_ntfy:
        res = send_ntfy(L, msg)
        ev["ntfy_done"] = res == "sent"
        ev["ntfy_status"] = res
        failed = failed or res == "failed"
    else:
        log("ntfy: redan skickad för den här handelsdagen.")
    if retry_email:
        res = send_email(L, msg)
        ev["email_done"] = res == "sent"
        ev["email_status"] = res
        failed = failed or res == "failed"
    else:
        log("E-post: redan skickat för den här handelsdagen.")
    ev["updated_at_utc"] = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    state["short_term_evening"] = ev
    save_state(state)
    if failed:
        fail("en notis kunde inte skickas – nästa schemalagda körning försöker igen", 7)
    return 0


if __name__ == "__main__":
    sys.exit(main())
