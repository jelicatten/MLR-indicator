#!/usr/bin/env python3
"""Daglig GLB-screener (Green Line Breakout enligt Dr. Eric Wish) för hela USA-börsen.

Körs av GitHub Actions-arbetsflödet .github/workflows/daily-glb.yml varje vardagsmorgon
och uppdaterar data/glb_history.json som visas på hemsidans GLB-flik:
  https://jelicatten.github.io/MLR-indicator/#glb

Skanningen är densamma som den ursprungliga screenern:
  * Universum: nasdaqlisted.txt + otherlisted.txt från Nasdaq Trader (stamaktier, inga ETF:er,
    warrants, units, rights, preferensaktier eller notes).
  * Filter: stängning >= 5 USD och 50-dagars snittvolym >= 100 000.
  * Green Line = högsta månadskurs (High) för en månadsstapel som var all-time high och vars
    nivå inte överträffats under de 3 följande hela månaderna. Senast ritade giltiga linjen används.
  * GLB = daglig stängning över Green Line som samtidigt är en ny ATH-stängning.
  * RWB (veckovis): lägsta av EMA 3, 5, 8, 10, 12, 15 över högsta av EMA 30, 35, 40, 45, 50, 60
    (vid kort historik 10v > 30v, markerat *). Information, inte krav.
  * 5 handelsdagars lookback: GLB under de senaste 5 handelsdagarna som fortfarande stänger
    över Green Line tas med, så att missade dagar fylls i.

Månadskurser cachas i GLB_CACHE_DIR (standard <repo>/.cache/glb) per kalendermånad, så att
dagskörningen slipper hämta hela månadshistoriken. Saknas cachen hämtas allt på nytt.

Dubblettskydd: om senaste handelsdagen i datan redan finns i scanned_dates (helgdag på
USA-börsen eller omkörning samma dag) ändras ingenting och inget mejl skickas, om inte --force.

Mejl (svenska) skickas via Gmail SMTP med GMAIL_ADDRESS, GMAIL_APP_PASSWORD och ALERT_EMAIL_TO
(samma som scripts/update_short_term.py). Saknas uppgifterna loggas det och körningen fortsätter.

Flaggor:
  --dry-run             skanna och visa vad som skulle ändras, skriv ingen fil, skicka inget mejl
  --no-email            uppdatera filen men skicka inget mejl
  --force               kör ihopslagning och mejl även om handelsdagen redan är skannad
  --test-email-render   bygg mejlet för senaste handelsdagen i data/glb_history.json utan att
                        skanna, skriva eller skicka; skriver ämne, klartext och HTML
  --render-dir DIR      katalog dit --test-email-render skriver email.html och email.txt
"""
from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import os
import sys
import time
import warnings
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import us_session  # noqa: E402

import numpy as np
import pandas as pd
import requests
import yfinance as yf

warnings.filterwarnings("ignore")

NASDAQ_URL = "https://www.nasdaqtrader.com/dynamic/symdir/nasdaqlisted.txt"
NY = ZoneInfo("America/New_York")
EPS = 1e-6  # tolerans för flyttalsjämförelser av priser


# ----------------------------------------------------------------- universum
OTHER_URL = "https://www.nasdaqtrader.com/dynamic/symdir/otherlisted.txt"
# Börskoder i otherlisted.txt (Nasdaq Trader): N=NYSE, A=NYSE American, P=NYSE Arca,
# Z=Cboe BZX, V=IEX. F används för NYSE Texas (t.ex. TXCP, CFR, DDS).
EXCH_MAP = {"N": "NYSE", "A": "AMEX", "P": "NYSEARCA", "Z": "CBOE", "V": "IEX", "F": "NYSETEXAS", "M": "NYSECHICAGO"}


def _fetch_list(url: str, fname: str, must: str) -> str:
    path = os.path.join(LIST_DIR, fname)
    try:
        txt = requests.get(url, timeout=60).text
        if must not in txt:
            raise RuntimeError("oväntat innehåll")
        with open(path, "w") as f:
            f.write(txt)
    except Exception as e:  # använd senast sparade lista
        if not os.path.exists(path):
            raise RuntimeError(f"kunde inte hämta {fname} ({e}) och ingen sparad kopia finns")
        print(f"VARNING: kunde inte hämta {fname} ({e}); använder sparad kopia.", file=sys.stderr)
        txt = open(path).read()
    return txt


def _filter_common(df: pd.DataFrame, symcol: str, stats: dict, tag: str) -> pd.DataFrame:
    df = df[~df[symcol].fillna("").str.startswith("File Creation")].copy()
    df = df[df[symcol].notna() & (df[symcol].str.strip() != "")]
    stats[f"{tag}_rader"] = len(df)
    df = df[df["ETF"] != "Y"]
    stats[f"{tag}_efter_borttagna_etf"] = len(df)
    df = df[df["Test Issue"] != "Y"]
    stats[f"{tag}_efter_borttagna_test"] = len(df)
    sym = df[symcol].str.strip()
    name = df["Security Name"].fillna("")
    # Symboler med '$' = preferensaktier/notes. Symboler med suffix .W/.U/.R/.WS = warrants/units/rights.
    # Suffix som .A/.B är aktieslag av stamaktier (t.ex. BRK.B, BF.A) och behålls om namnet är stamaktie.
    dollar = sym.str.contains(r"\$", regex=True)
    wur = sym.str.contains(r"\.(WS|W|U|R|RT)$", regex=True)
    other_special = sym.str.contains(r"[\^=/ ]", regex=True)
    # Icke-stamaktier enligt namn: teckningsoptioner, units, rights, preferensaktier, skuldebrev/notes, ETN.
    # MLP-stamandelar ("Common Units representing Limited Partner Interests") behålls.
    noncommon = name.str.contains(
        r"warrant|\bunits?\b|\brights?\b|preferred|preference|\bnotes?\b|debenture|%|\bETNs?\b|exchange[- ]traded notes?",
        case=False, regex=True,
    )
    keep_lp = name.str.contains(
        r"common units,? representing (limited partner|limited partnership|limited liability company)",
        case=False, regex=True)
    noncommon &= ~keep_lp
    # "Preferred Bank" är ett bolagsnamn, inte preferensaktie
    noncommon &= ~name.str.contains(r"^Preferred Bank - Common Stock", case=False, regex=True)
    drop = dollar | wur | other_special | noncommon
    stats[f"{tag}_borttagna_dollar_symbol"] = int(dollar.sum())
    stats[f"{tag}_borttagna_warrant_unit_right_suffix"] = int((wur & ~dollar).sum())
    stats[f"{tag}_borttagna_icke_stamaktier_namn"] = int((noncommon & ~dollar & ~wur & ~other_special).sum())
    stats[f"{tag}_borttagna_totalt"] = int(drop.sum())
    df = df[~drop].copy()
    df["Symbol"] = df[symcol].str.strip()
    stats[f"{tag}_kvar"] = len(df)
    return df


def load_universe() -> tuple[pd.DataFrame, dict]:
    stats: dict = {}
    nq = pd.read_csv(io.StringIO(_fetch_list(NASDAQ_URL, "nasdaqlisted.txt", "Symbol|Security Name")),
                     sep="|", dtype=str, keep_default_na=False, na_values=[""])
    ot = pd.read_csv(io.StringIO(_fetch_list(OTHER_URL, "otherlisted.txt", "ACT Symbol|Security Name")),
                     sep="|", dtype=str, keep_default_na=False, na_values=[""])
    for d, c in ((nq, "Symbol"), (ot, "ACT Symbol")):
        foot = d[c].fillna("").str.startswith("File Creation")
        if foot.any():
            stats.setdefault("listor_skapade", []).append(d.loc[foot, c].iloc[0].replace("File Creation Time:", "").strip())
    nq = _filter_common(nq, "Symbol", stats, "nasdaq")
    nq["Bors"] = "NASDAQ"
    ot = _filter_common(ot, "ACT Symbol", stats, "ovriga")
    ot["Bors"] = ot["Exchange"].map(EXCH_MAP).fillna(ot["Exchange"])
    stats["ovriga_per_bors"] = ot["Bors"].value_counts().to_dict()
    cols = ["Symbol", "Security Name", "Bors"]
    df = pd.concat([nq[cols], ot[cols]], ignore_index=True)
    dup = df["Symbol"].duplicated()
    stats["dubbletter_borttagna"] = int(dup.sum())
    df = df[~dup].copy()
    df["Yahoo"] = df["Symbol"].str.replace(".", "-", regex=False)
    stats["skannade"] = len(df)
    stats["per_bors"] = df["Bors"].value_counts().to_dict()
    return df.reset_index(drop=True), stats


# ----------------------------------------------------------------- nedladdning
def _extract(data: pd.DataFrame, tickers: list[str]) -> dict[str, pd.DataFrame]:
    out = {}
    if data is None or len(data) == 0:
        return out
    if isinstance(data.columns, pd.MultiIndex):
        avail = set(data.columns.get_level_values(0))
        for t in tickers:
            if t in avail:
                d = data[t].dropna(subset=["Close"])
                if len(d):
                    out[t] = d.copy()
    else:
        d = data.dropna(subset=["Close"])
        if len(d):
            out[tickers[0]] = d.copy()
    return out


def download_batch(tickers: list[str], **kw) -> dict[str, pd.DataFrame]:
    for attempt in range(3):
        try:
            data = yf.download(tickers, group_by="ticker", auto_adjust=False, progress=False,
                               threads=True, **kw)
            res = _extract(data, tickers)
            if res or attempt == 2:
                return res
        except Exception as e:
            print(f"  nedladdningsfel ({e}), försök {attempt+1}", file=sys.stderr)
        time.sleep(3 * (attempt + 1))
    return {}


def download_many(tickers: list[str], batch: int, label: str, **kw) -> dict[str, pd.DataFrame]:
    out: dict[str, pd.DataFrame] = {}
    for i in range(0, len(tickers), batch):
        chunk = tickers[i:i + batch]
        out.update(download_batch(chunk, **kw))
        print(f"  {label}: {min(i+batch, len(tickers))}/{len(tickers)} tickers, {len(out)} med data",
              file=sys.stderr)
    # ett extra försök för tickers som saknas (kan vara tillfälliga fel)
    missing = [t for t in tickers if t not in out]
    if missing:
        for i in range(0, len(missing), 50):
            out.update(download_batch(missing[i:i + 50], **kw))
        print(f"  {label}: efter omförsök saknas {len([t for t in tickers if t not in out])}",
              file=sys.stderr)
    return out


def month_is_complete(last_trade: pd.Timestamp, now_ny: dt.datetime) -> bool:
    """Är månaden som last_trade tillhör avslutad?"""
    m_end = (last_trade + pd.offsets.MonthEnd(0)).normalize()
    if now_ny.date() > m_end.date():
        return True
    # sista handelsdagen i månaden: sista vardagen (börshelger på månadens sista dag är sällsynta)
    d = m_end
    while d.weekday() >= 5:
        d -= pd.Timedelta(days=1)
    return last_trade.normalize() >= d and (now_ny.date() > last_trade.date() or us_session.today_bar_complete(now_ny))


def get_monthly(tickers: list[str], batch: int, refresh: bool) -> tuple[dict[str, pd.DataFrame], str]:
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, "monthly.pkl")
    meta_path = os.path.join(CACHE, "monthly_meta.txt")
    now_ny = dt.datetime.now(NY)
    cur_month = now_ny.strftime("%Y-%m")
    cached, meta = {}, ""
    if os.path.exists(path) and os.path.exists(meta_path) and not refresh:
        meta = open(meta_path).read().strip()
        if meta == cur_month:
            cached = pd.read_pickle(path)
    if cached:
        missing = [t for t in tickers if t not in cached]
        if missing:
            print(f"  månadscache: hämtar {len(missing)} saknade tickers", file=sys.stderr)
            cached.update(download_many(missing, batch, "månad (saknade)", period="max",
                                        interval="1mo", actions=True))
            pd.to_pickle(cached, path)
        return cached, f"cache från {meta}"
    data = download_many(tickers, batch, "månad", period="max", interval="1mo", actions=True)
    if data and len(data) >= 0.5 * len(tickers):
        pd.to_pickle(data, path)
        with open(meta_path, "w") as f:
            f.write(cur_month)
    return data, "nyhämtad"


# ----------------------------------------------------------------- GLB-logik
def completed_monthly(m: pd.DataFrame, last_complete: bool, last_trade: pd.Timestamp) -> pd.DataFrame:
    m = m.dropna(subset=["High", "Close"]).copy()
    m.index = pd.to_datetime(m.index).tz_localize(None)
    if not last_complete:
        m = m[m.index < last_trade.normalize().replace(day=1)]
    return m


def green_lines(m: pd.DataFrame) -> list[dict]:
    """Alla giltiga gröna linjer i månadsserien (endast avslutade månader)."""
    H = m["High"].to_numpy(dtype=float)
    n = len(H)
    res = []
    if n < 4:
        return res
    runmax_prev = np.concatenate([[-np.inf], np.maximum.accumulate(H)[:-1]])
    for i in range(n - 3):
        if H[i] + EPS < runmax_prev[i]:
            continue  # inte all-time high vid den månaden
        nxt = H[i + 1:i + 4]
        if np.nanmax(nxt) > H[i] + EPS:
            continue  # överträffad inom 3 månader
        # om en senare stapel når exakt samma ATH-nivå utan att överträffa den,
        # räknas konsolideringen från den senaste stapeln på nivån (linjen ritas ändå på samma nivå)
        res.append({"i": i, "level": float(H[i]), "month": m.index[i],
                    "valid_from_month": m.index[i + 3] + pd.offsets.MonthBegin(1)})
    return res


def split_events(m: pd.DataFrame, d: pd.DataFrame) -> list[pd.Timestamp]:
    ev = []
    for df in (m, d):
        if df is not None and "Stock Splits" in df.columns:
            s = df["Stock Splits"].fillna(0)
            ev += [pd.Timestamp(x).tz_localize(None) for x in s[s > 0].index]
    return sorted(set(ev))


def analyse(sym: str, m_all: pd.DataFrame, d: pd.DataFrame, last_trade: pd.Timestamp,
            last_complete: bool, lookback: int) -> dict | None:
    d = d.dropna(subset=["Close"]).copy()
    d.index = pd.to_datetime(d.index).tz_localize(None)
    d = d[d.index <= last_trade]
    if len(d) < 2 or d.index[-1] != last_trade:
        return {"status": "ingen_handel_senaste_dag"}
    m = completed_monthly(m_all, last_complete, last_trade)
    gls = green_lines(m)
    if not gls:
        return {"status": "ingen_green_line"}
    gl = gls[-1]
    level = gl["level"]
    close = d["Close"].astype(float)
    high = d["High"].astype(float)
    # dagliga data från och med månaden efter de 3 konsolideringsmånaderna
    after = d[d.index >= gl["valid_from_month"]]
    # kontroll: månadsdata och dagsdata ska vara på samma (splittjusterade) skala
    info = {"status": "ok", "gl_level": level, "gl_month": gl["month"],
            "gl_valid_from": gl["valid_from_month"], "n_gl": len(gls)}
    if len(after) == 0:
        info["status"] = "gl_ej_giltig_an"
        return info
    c = close.to_numpy()
    idx = close.index
    above = c > level + EPS
    # korsningar: stängning över GL efter stängning på/under GL
    cross = np.zeros(len(c), dtype=bool)
    cross[1:] = above[1:] & ~above[:-1]
    cross_dates = [idx[k] for k in np.where(cross)[0] if idx[k] >= gl["valid_from_month"]]
    info["cross_dates"] = cross_dates
    info["close"] = float(c[-1])
    info["above_now"] = bool(above[-1])
    # första gången någonsin som kursen handlades över GL (high) efter att linjen blev giltig
    br = after[after["High"].astype(float) > level + EPS]
    info["first_trade_above"] = br.index[0] if len(br) else None
    # senaste GLB = senaste korsning uppåt
    info["last_cross"] = cross_dates[-1] if cross_dates else None

    # NY ATH-STÄNGNING: bloggen (2021-05-31) säger att aktien "break out to close at a new ATH".
    # En GLB-dag kräver därför både stängning över Green Line OCH stängning över alla tidigare
    # handlade kurser (högsta High före dagen). Tidigare högsta High = högsta avslutade månads-High
    # före dagens månad, kombinerat med dagliga High tidigare under samma månad.
    h = high.to_numpy()
    month_start = idx.to_period("M").to_timestamp()
    m_high = m["High"].astype(float)
    m_cummax = m_high.cummax()
    prior_ath = np.full(len(c), np.nan)
    run_month = None
    run_hi = -np.inf
    for k in range(len(c)):
        ms = month_start[k]
        if run_month is None or ms != run_month:
            run_month = ms
            run_hi = -np.inf
            prev_months = m_cummax[m_cummax.index < ms]
            base_hi = float(prev_months.iloc[-1]) if len(prev_months) else -np.inf
        prior_ath[k] = max(base_hi, run_hi)
        run_hi = max(run_hi, h[k])
    info["prior_ath_last"] = float(prior_ath[-1])
    new_ath_close = c > prior_ath + EPS
    signal = np.zeros(len(c), dtype=bool)
    k = 1
    while k < len(c):
        if above[k] and not above[k - 1] and idx[k] >= gl["valid_from_month"]:
            # sammanhängande period med stängning över GL: GLB = första nya ATH-stängningen i perioden
            j = k
            while j < len(c) and above[j]:
                if new_ath_close[j]:
                    signal[j] = True
                    break
                j += 1
            k = j + 1
        else:
            k += 1
    sig_dates = [idx[k] for k in np.where(signal)[0]]
    info["signal_dates"] = sig_dates
    info["cross_dates_all"] = cross_dates
    info["last_cross_raw"] = info["last_cross"]
    info["last_cross"] = sig_dates[-1] if sig_dates else None
    info["cross_dates"] = sig_dates
    # antal tidigare korsningar uppåt (för att markera återtag efter misslyckad GLB)
    vol = d["Volume"].astype(float)
    info["vol"] = float(vol.iloc[-1])
    info["vol50"] = float(vol.iloc[-50:].mean()) if len(vol) >= 50 else float("nan")
    # fördubblad från lägsta under senaste året (önskemål, ej krav, enligt bloggen 2018)
    yr = d[d.index > last_trade - pd.Timedelta(days=365)]
    lo = float(yr["Low"].astype(float).min()) if len(yr) else float("nan")
    info["low_1y"] = lo
    info["doubled"] = bool(info["close"] >= 2 * lo) if lo == lo and lo > 0 else None
    info["first_month"] = m.index[0]
    info["n_months"] = len(m)
    # split-kontroll: split under de senaste 12 månaderna
    ev = split_events(m_all, d)
    info["recent_split"] = any(e > last_trade - pd.Timedelta(days=365) for e in ev)
    # skala-kontroll: månadens high för senaste avslutade månad vs dagliga high samma månad
    return info


SHORT_W = [3, 5, 8, 10, 12, 15]
LONG_W = [30, 35, 40, 45, 50, 60]


def rwb_status(d: pd.DataFrame, last_trade: pd.Timestamp) -> tuple[str, str]:
    """RWB enligt Dr. Wishs glossary: 6 korta vecko-EMA (3,5,8,10,12,15) över 6 långa
    vecko-EMA (30,35,40,45,50,60) med ett mellanrum emellan.
    Screener-tolkning: Ja om den LÄGSTA av de 6 korta ligger över den HÖGSTA av de 6 långa.
    Om historiken är kortare än 60 veckor används 10v-EMA > 30v-EMA (markerat med *)."""
    d = d.dropna(subset=["Close"]).copy()
    d.index = pd.to_datetime(d.index).tz_localize(None)
    d = d[d.index <= last_trade]
    if len(d) < 15:
        return "–", "för kort historik"
    w = d["Close"].astype(float).resample("W-FRI").last().dropna()
    n = len(w)
    if n >= 60:
        es = [w.ewm(span=k, adjust=False).mean().iloc[-1] for k in SHORT_W]
        el = [w.ewm(span=k, adjust=False).mean().iloc[-1] for k in LONG_W]
        ok = min(es) > max(el)
        return ("Ja" if ok else "Nej"), f"{n} veckor"
    if n >= 30:
        e10 = w.ewm(span=10, adjust=False).mean().iloc[-1]
        e30 = w.ewm(span=30, adjust=False).mean().iloc[-1]
        return ("Ja*" if e10 > e30 else "Nej*"), f"{n} veckor, 10v>30v"
    return "–", f"{n} veckor, för kort historik"


def months_between(a: pd.Timestamp, b: pd.Timestamp) -> int:
    return (b.year - a.year) * 12 + (b.month - a.month)




# ----------------------------------------------------------------- sökvägar
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, ".."))
HISTORY_PATH = os.path.join(ROOT, "data", "glb_history.json")
CACHE = os.environ.get("GLB_CACHE_DIR") or os.path.join(ROOT, ".cache", "glb")
if not os.path.isabs(CACHE):
    CACHE = os.path.join(ROOT, CACHE)
LIST_DIR = CACHE

STO = ZoneInfo("Europe/Stockholm")
SITE = "https://jelicatten.github.io/MLR-indicator/#glb"
MIN_PRICE = 5.0
MIN_VOL = 100000
LOOKBACK_DAYS = 5
BATCH = 150
MIN_DAILY_COVERAGE = 0.5  # avbryt om färre än hälften av aktierna har dagskurser

MON = ["jan", "feb", "mar", "apr", "maj", "jun", "jul", "aug", "sep", "okt", "nov", "dec"]
WD = ["måndag", "tisdag", "onsdag", "torsdag", "fredag", "lördag", "söndag"]


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def sv_date(iso: str, weekday: bool = False) -> str:
    d = dt.date.fromisoformat(iso)
    s = f"{d.day} {MON[d.month - 1]} {d.year}"
    return f"{WD[d.weekday()]} {s}" if weekday else s


def _round(x, nd):
    if x is None:
        return None
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    if f != f or np.isinf(f):
        return None
    return round(f, nd)


# ----------------------------------------------------------------- skanning
def drop_incomplete_today(daily: dict, now_ny: dt.datetime) -> dict:
    """Ta bort staplar från sessioner som inte är avslutade (dagens stapel före 16:30 New York-tid)."""
    cutoff = pd.Timestamp(us_session.last_allowed_date(now_ny))
    out = {}
    dropped = 0
    for t, df in daily.items():
        idx = pd.to_datetime(df.index).tz_localize(None)
        mask = idx.normalize() <= cutoff
        if not mask.all():
            dropped += 1
            df = df[mask]
        if len(df):
            out[t] = df
    if dropped:
        log(f"Ej avslutad stapel efter {cutoff.date()} (kl. {now_ny:%H:%M} New York) "
            f"– borttagen för {dropped} tickers.")
    return out


def scan(refresh_monthly: bool = False) -> dict:
    """Kör GLB-skanningen. Returnerar senaste handelsdag, universumstorlek och rader i JSON-format."""
    t0 = time.time()
    os.makedirs(CACHE, exist_ok=True)
    uni, stats = load_universe()
    uni_yahoo = dict(zip(uni["Symbol"], uni["Yahoo"]))
    tickers = uni["Yahoo"].tolist()
    log(f"Universum: {stats.get('skannade')} aktier {stats.get('per_bors')}")

    monthly, msrc = get_monthly(tickers, BATCH, refresh_monthly)
    log(f"Månadsdata: {msrc}, {len(monthly)} tickers")
    daily = download_many(tickers, BATCH, "daglig", period="2y", interval="1d", actions=True)
    now_ny = dt.datetime.now(NY)
    daily = drop_incomplete_today(daily, now_ny)
    if len(daily) < MIN_DAILY_COVERAGE * len(tickers):
        raise RuntimeError(f"bara {len(daily)} av {len(tickers)} aktier har dagskurser – avbryter utan att ändra något")

    lasts = pd.Series([pd.to_datetime(v.index[-1]).tz_localize(None) for v in daily.values()])
    last_trade = lasts.mode().iloc[0]
    last_complete = month_is_complete(last_trade, now_ny)
    log(f"Senaste handelsdag: {last_trade.date()}, månaden avslutad: {last_complete}")

    rows = []
    status_count: dict[str, int] = {}
    for _, r in uni.iterrows():
        y = r["Yahoo"]
        if y not in daily or y not in monthly:
            status_count["saknar_data"] = status_count.get("saknar_data", 0) + 1
            continue
        try:
            info = analyse(y, monthly[y], daily[y], last_trade, last_complete, LOOKBACK_DAYS)
        except Exception as e:
            status_count["fel"] = status_count.get("fel", 0) + 1
            log(f"  fel {y}: {e}")
            continue
        st = info["status"]
        status_count[st] = status_count.get(st, 0) + 1
        if st != "ok":
            continue
        info["symbol"] = r["Symbol"]
        info["name"] = r["Security Name"]
        info["bors"] = r["Bors"]
        rows.append(info)

    ref = daily.get("AAPL")
    if ref is None:
        ref = max(daily.values(), key=len)
    tdays = list(pd.to_datetime(ref.index).tz_localize(None))
    tdays = [x for x in tdays if x <= last_trade]
    window = tdays[-LOOKBACK_DAYS:]

    hits = []
    for x in rows:
        lc = x["last_cross"]
        if lc is None or not x["above_now"]:
            continue
        if lc not in window:
            continue
        prior = [c for c in x["cross_dates_all"] if c < lc]
        x["atertag"] = len(prior) > 0
        x["bas_man"] = months_between(pd.Timestamp(x["gl_month"]), last_trade)
        dd = daily[uni_yahoo[x["symbol"]]].copy()
        dd.index = pd.to_datetime(dd.index).tz_localize(None)
        dd = dd[dd.index <= last_trade]
        vol = dd["Volume"].astype(float)
        pos = dd.index.get_loc(lc)
        x["vol_glb"] = float(vol.iloc[pos])
        prior_vol = vol.iloc[max(0, pos - 50):pos]
        x["vol50_fore"] = float(prior_vol.mean()) if len(prior_vol) >= 20 else float("nan")
        x["rwb"], x["rwb_info"] = rwb_status(dd, last_trade)
        hits.append(x)

    entries = []
    for x in hits:
        close = float(x["close"])
        vol50 = float(x["vol50"])
        if not (close >= MIN_PRICE and vol50 >= MIN_VOL):
            continue  # klarar inte likviditetsfiltret
        avst = (close / float(x["gl_level"]) - 1) * 100
        kvot = x["vol_glb"] / x["vol50_fore"] if x["vol50_fore"] == x["vol50_fore"] and x["vol50_fore"] else float("nan")
        kom = []
        if kvot == kvot and kvot > 1.3:
            kom.append("hög volym (>1,3×)")
        if x["atertag"]:
            kom.append("återtag efter tidigare GLB")
        if x["recent_split"]:
            kom.append("split senaste 12 mån – kontrollera")
        if x["doubled"] is False:
            kom.append("ej fördubblad från 1-årslägsta")
        entries.append({
            "glb_date": pd.Timestamp(x["last_cross"]).strftime("%Y-%m-%d"),
            "ticker": x["symbol"],
            "name": str(x["name"]).strip(),
            "exchange": x["bors"],
            "tv_url": f"https://www.tradingview.com/chart/?symbol={x['bors']}:{x['symbol']}",
            "close": _round(close, 4),
            "green_line": _round(x["gl_level"], 4),
            "gl_date": pd.Timestamp(x["gl_month"]).strftime("%Y-%m"),
            "base_months": int(x["bas_man"]),
            "pct_above_gl": _round(avst, 2),
            "rwb": x["rwb"] or "–",
            "vol_ratio": _round(kvot, 2),
            "comment": ", ".join(kom),
        })
    day = last_trade.strftime("%Y-%m-%d")
    log(f"Skanning klar på {time.time() - t0:.0f} s; GLB i fönstret efter filter: {len(entries)}, "
        f"varav {sum(1 for e in entries if e['glb_date'] == day)} senaste handelsdagen; status {status_count}")
    return {"latest_trading_date": day, "universe_count": int(len(uni)), "entries": entries}


# ----------------------------------------------------------------- historik
def sort_key(e: dict):
    pct = e.get("pct_above_gl")
    vol = e.get("vol_ratio")
    return (
        e.get("glb_date") or "",
        pct if isinstance(pct, (int, float)) else float("-inf"),
        vol if isinstance(vol, (int, float)) else float("-inf"),
        e.get("ticker") or "",
    )


def load_history(path: str) -> dict:
    if not os.path.exists(path):
        return {"updated_at": None, "latest_trading_date": None, "universe_count": None,
                "scanned_dates": [], "entries": []}
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"{path} har oväntat format (inte ett JSON-objekt)")
    data.setdefault("entries", [])
    data.setdefault("scanned_dates", [])
    return data


def merge_history(hist: dict, res: dict) -> tuple[dict, list[dict], bool]:
    """Slå ihop skanningens rader med historiken. Befintliga rader skrivs aldrig över."""
    existing = {}
    for e in hist["entries"]:
        existing[(e.get("glb_date"), e.get("ticker"))] = e
    added = []
    for r in res["entries"]:
        key = (r["glb_date"], r["ticker"])
        if key in existing:
            continue
        existing[key] = r
        added.append(r)
    entries = sorted(existing.values(), key=sort_key, reverse=True)
    day = res["latest_trading_date"]
    scanned = sorted(set(hist.get("scanned_dates") or []) | {day})
    prev_latest = hist.get("latest_trading_date")
    latest = max([d for d in [prev_latest, day] if d])

    new_hist = dict(hist)
    new_hist["latest_trading_date"] = latest
    if res.get("universe_count") and day >= (prev_latest or ""):
        new_hist["universe_count"] = res["universe_count"]
    new_hist["scanned_dates"] = scanned
    new_hist["entries"] = entries

    def comparable(d):
        return {k: v for k, v in d.items() if k != "updated_at"}

    changed = comparable(new_hist) != comparable(hist) or not os.path.exists(HISTORY_PATH)
    new_hist["updated_at"] = (dt.datetime.now(STO).replace(microsecond=0).isoformat()
                              if changed else hist.get("updated_at"))
    ordered = {k: new_hist.get(k) for k in ["updated_at", "latest_trading_date", "universe_count", "scanned_dates", "entries"]}
    for k, v in new_hist.items():
        if k not in ordered:
            ordered[k] = v
    return ordered, added, changed


def write_history(path: str, data: dict) -> None:
    import tempfile
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".glb_history.", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


# ----------------------------------------------------------------- mejl
def sv_n(v, d=2) -> str:
    if v is None or not isinstance(v, (int, float)) or v != v:
        return "–"
    return f"{v:,.{d}f}".replace(",", "\u00a0").replace(".", ",")


def build_email(day: str, day_rows: list[dict], universe_count, added: list[dict] | None = None) -> dict:
    import html as _html
    n = len(day_rows)
    if n == 0:
        subject = f"GLB: Inga nya utbrott ({day})"
    elif n == 1:
        subject = f"GLB: 1 nytt utbrott ({day})"
    else:
        subject = f"GLB: {n} nya utbrott ({day})"
    earlier = [a for a in (added or []) if a.get("glb_date") != day]
    uni_txt = f"{int(universe_count):,}".replace(",", "\u00a0") if universe_count else None

    # klartext
    t = [f"GLB-screenern (Green Line Breakout enligt Dr. Eric Wish) – {sv_date(day, weekday=True)}", ""]
    if n:
        t.append(f"{n} {'ny GLB' if n == 1 else 'nya GLB'} senaste handelsdagen:")
        t.append("")
        for r in day_rows:
            t.append(f"- {r['ticker']} ({r.get('exchange') or ''}) {r.get('name') or ''}")
            t.append(f"    Stängning {sv_n(r.get('close'))} $ | Green Line {sv_n(r.get('green_line'))} $ ({r.get('gl_date') or ''}) | "
                     f"{sv_n(r.get('pct_above_gl'), 1)} % över GL | Bas {r.get('base_months') if r.get('base_months') is not None else '–'} mån | "
                     f"RWB {r.get('rwb') or '–'} | Vol vs 50d {sv_n(r.get('vol_ratio'))}×")
            if r.get("comment"):
                t.append(f"    Kommentar: {r['comment']}")
            t.append(f"    {r.get('tv_url') or ''}")
    else:
        t.append("Inga nya GLB senaste handelsdagen. Skanningen har körts som vanligt.")
    if earlier:
        t.append("")
        t.append("Nya rader från tidigare dagar i historiken: " +
                 ", ".join(f"{a['ticker']} ({a['glb_date']})" for a in earlier))
    t.append("")
    if uni_txt:
        t.append(f"Skannade amerikanska aktier: {uni_txt}. Filter: stängning ≥ 5 $ och 50-dagars snittvolym ≥ 100 000.")
    t.append(f"Hela listan och historiken: {SITE}")
    text = "\n".join(t) + "\n"

    # HTML
    e = _html.escape
    th = ('style="padding:6px 8px;border-bottom:2px solid #2e7d32;text-align:{a};'
          'font-size:13px;color:#1b5e20;white-space:nowrap"')
    td = 'style="padding:6px 8px;border-bottom:1px solid #e0e0e0;text-align:{a};font-size:13px;vertical-align:top"'
    h = []
    h.append('<div style="font-family:Arial,Helvetica,sans-serif;color:#222;max-width:900px">')
    h.append(f'<h2 style="color:#1b5e20;margin:0 0 4px 0">{e(subject)}</h2>')
    h.append(f'<p style="margin:0 0 14px 0;color:#555">Green Line Breakout enligt Dr. Eric Wish – {e(sv_date(day, weekday=True))}</p>')
    if n:
        cols = [("Ticker", "left"), ("Bolag", "left"), ("Börs", "left"), ("Stängning ($)", "right"),
                ("Green Line ($)", "right"), ("GL-månad", "left"), ("% över GL", "right"), ("Bas (mån)", "right"),
                ("RWB", "left"), ("Vol vs 50d (×)", "right"), ("Kommentar", "left")]
        h.append('<table style="border-collapse:collapse;width:100%" cellspacing="0" cellpadding="0">')
        h.append("<tr>" + "".join(f"<th {th.format(a=a)}>{e(c)}</th>" for c, a in cols) + "</tr>")
        for i, r in enumerate(day_rows):
            url = str(r.get("tv_url") or "")
            if not url.startswith("https://www.tradingview.com/"):
                url = f"https://www.tradingview.com/chart/?symbol={r.get('exchange') or ''}:{r.get('ticker') or ''}"
            bg = ' style="background:#f6faf6"' if i % 2 else ""
            bm = r.get("base_months")
            vals = [
                (f'<a href="{e(url)}" style="color:#1b5e20;font-weight:bold">{e(r.get("ticker") or "")}</a>', "left"),
                (e(r.get("name") or ""), "left"),
                (e(r.get("exchange") or ""), "left"),
                (sv_n(r.get("close")), "right"),
                (sv_n(r.get("green_line")), "right"),
                (e(r.get("gl_date") or ""), "left"),
                (sv_n(r.get("pct_above_gl"), 1), "right"),
                ("–" if bm is None else str(bm), "right"),
                (e(r.get("rwb") or "–"), "left"),
                (sv_n(r.get("vol_ratio")), "right"),
                (e(r.get("comment") or ""), "left"),
            ]
            h.append(f"<tr{bg}>" + "".join(f"<td {td.format(a=a)}>{v}</td>" for v, a in vals) + "</tr>")
        h.append("</table>")
        h.append('<p style="font-size:12px;color:#666;margin:8px 0 0 0">Klicka på tickern för att öppna grafen i TradingView.</p>')
    else:
        h.append('<p style="font-size:15px">Inga nya GLB senaste handelsdagen. Skanningen har körts som vanligt.</p>')
    if earlier:
        h.append('<p style="font-size:13px">Nya rader från tidigare dagar i historiken: ' +
                 e(", ".join(f"{a['ticker']} ({a['glb_date']})" for a in earlier)) + "</p>")
    h.append(f'<p style="margin:18px 0 6px 0"><a href="{SITE}" style="display:inline-block;background:#2e7d32;color:#fff;'
             f'padding:9px 16px;border-radius:4px;text-decoration:none;font-weight:bold">Öppna GLB-fliken på hemsidan</a></p>')
    foot = "Skannade amerikanska aktier: " + uni_txt + ". " if uni_txt else ""
    h.append(f'<p style="font-size:12px;color:#777;margin-top:14px">{foot}Filter: stängning ≥ 5 $ och 50-dagars snittvolym ≥ 100 000. '
             f'Källa: Nasdaq Trader och Yahoo Finance.<br><a href="{SITE}" style="color:#1b5e20">{SITE}</a></p>')
    h.append("</div>")
    return {"subject": subject, "text": text, "html": "\n".join(h)}


def send_email(msg: dict) -> bool:
    import smtplib
    from email.message import EmailMessage
    from email.utils import formataddr
    addr = (os.environ.get("GMAIL_ADDRESS") or "").strip()
    pw = (os.environ.get("GMAIL_APP_PASSWORD") or "").replace(" ", "").strip()
    to = (os.environ.get("ALERT_EMAIL_TO") or "").strip() or addr
    if not addr or not pw:
        log("E-post: GMAIL_ADDRESS eller GMAIL_APP_PASSWORD är inte satt – hoppar över mejlet.")
        return False
    m = EmailMessage()
    m["Subject"] = msg["subject"]
    m["From"] = formataddr(("GLB-screenern", addr))
    m["To"] = to
    m.set_content(msg["text"])
    m.add_alternative(msg["html"], subtype="html")
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(addr, pw)
            s.send_message(m)
        log(f"E-post: mejl skickat ({msg['subject']}).")
        return True
    except Exception as ex:
        log(f"E-post: kunde inte skicka ({type(ex).__name__}).")
        return False


def day_entries(hist: dict, day: str) -> list[dict]:
    rows = [x for x in hist.get("entries", []) if x.get("glb_date") == day]
    return sorted(rows, key=sort_key, reverse=True)


# ----------------------------------------------------------------- main
def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Daglig GLB-screener för USA-börsen som uppdaterar data/glb_history.json")
    ap.add_argument("--dry-run", action="store_true", help="skriv ingen fil och skicka inget mejl")
    ap.add_argument("--no-email", action="store_true", help="skicka inget mejl")
    ap.add_argument("--force", action="store_true", help="behandla dagen även om den redan finns i scanned_dates")
    ap.add_argument("--test-email-render", action="store_true",
                    help="rendera mejlet för senaste handelsdagen i historiken utan att skanna, skriva eller skicka")
    ap.add_argument("--render-dir", default=None, help="katalog för email.html/email.txt vid --test-email-render")
    ap.add_argument("--refresh-monthly", action="store_true", help="hämta om månadskurserna även om cachen är aktuell")
    args = ap.parse_args()

    if args.test_email_render:
        hist = load_history(HISTORY_PATH)
        day = hist.get("latest_trading_date") or dt.datetime.now(STO).strftime("%Y-%m-%d")
        msg = build_email(day, day_entries(hist, day), hist.get("universe_count"))
        print("Ämne: " + msg["subject"])
        print()
        print(msg["text"])
        if args.render_dir:
            os.makedirs(args.render_dir, exist_ok=True)
            with open(os.path.join(args.render_dir, "email.html"), "w", encoding="utf-8") as f:
                f.write(msg["html"])
            with open(os.path.join(args.render_dir, "email.txt"), "w", encoding="utf-8") as f:
                f.write("Ämne: " + msg["subject"] + "\n\n" + msg["text"])
            log(f"Skrev {os.path.join(args.render_dir, 'email.html')}")
        else:
            print(msg["html"])
        return 0

    hist = load_history(HISTORY_PATH)
    res = scan(args.refresh_monthly)
    day = res["latest_trading_date"]
    scanned = set(hist.get("scanned_dates") or [])
    emailed = hist.get("emailed_dates")
    if emailed is None:
        # Äldre historikfiler saknar emailed_dates: alla tidigare skannade dagar räknas som mejlade.
        emailed = list(hist.get("scanned_dates") or [])
    emailed = set(emailed)
    if day in scanned and not args.force:
        if day not in emailed and not args.dry_run and not args.no_email:
            log(f"Handelsdagen {day} är redan skannad men mejlet för dagen blev inte skickat – försöker skicka igen.")
            msg = build_email(day, day_entries(hist, day), hist.get("universe_count"), None)
            log("Ämne: " + msg["subject"])
            if send_email(msg):
                hist = dict(hist)
                hist["emailed_dates"] = sorted(emailed | {day})
                write_history(HISTORY_PATH, hist)
                return 0
            log("E-post: mejlet kunde fortfarande inte skickas.")
            return 1
        log(f"Handelsdagen {day} är redan skannad (finns i scanned_dates) – helgdag eller omkörning. "
            "Ingen ändring av historiken och inget mejl.")
        return 0
    if day in scanned:
        log(f"Handelsdagen {day} är redan skannad, men --force är angiven – fortsätter.")

    new_hist, added, changed = merge_history(hist, res)
    log(f"Nya rader: {len(added)}" + (": " + ", ".join(f"{a['ticker']} ({a['glb_date']})" for a in added) if added else ""))
    if args.dry_run:
        log("Dry-run: skriver ingen fil och skickar inget mejl.")
    elif changed:
        new_hist["emailed_dates"] = sorted(emailed)
        write_history(HISTORY_PATH, new_hist)
        log(f"Skrev {os.path.relpath(HISTORY_PATH, ROOT)}: {len(new_hist['entries'])} rader totalt.")
    else:
        log("Ingen ändring i historikfilen.")

    rows_today = day_entries(new_hist, day)
    msg = build_email(day, rows_today, new_hist.get("universe_count"), added)
    log("Ämne: " + msg["subject"])
    if args.dry_run:
        print(msg["text"])
    elif args.no_email:
        log("E-post: --no-email angiven, skickar inget mejl.")
    else:
        if send_email(msg):
            h = load_history(HISTORY_PATH)
            h["emailed_dates"] = sorted(set(h.get("emailed_dates") or emailed) | {day})
            write_history(HISTORY_PATH, h)
        else:
            log(f"E-post: mejlet för {day} skickades inte – nästa schemalagda körning försöker igen.")
            return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        log(f"FEL: {exc}")
        sys.exit(1)
