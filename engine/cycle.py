#!/usr/bin/env python3
"""MEME DESK - PAPER ONLY Solana meme coin desk. No wallet, no keys, no transactions.
Run:   python3 /workspace/meme-desk/cycle.py            (one cycle)
       python3 /workspace/meme-desk/cycle.py --stop-all (sell all, block new buys)
       python3 /workspace/meme-desk/cycle.py --resume   (allow buys again)
       python3 /workspace/meme-desk/cycle.py --status   (print state, no trading)
Only public read-only HTTP GETs (DexScreener, RugCheck) are used."""
import json, os, sys, time, math, fcntl, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

BASE = os.environ.get("DESK_DIR") or os.path.dirname(os.path.abspath(__file__))  # DESK_DIR: state dir when run in GitHub Actions
LEDGER = os.path.join(BASE, "ledger.json")
LOGF = os.path.join(BASE, "log.txt")
DESK = os.path.join(BASE, "desk.json")
LOCK = os.path.join(BASE, ".cycle.lock")
TZ = timezone(timedelta(hours=2))  # Africa/Maputo (UTC+2, no DST)

START_BAL = 500.0
MAX_OPEN = 5
BUY_PCT = 0.15
FEE = 0.01                     # ~1% slippage+fees per side
PERIOD_START = datetime(2026, 12, 9, 1, 34, tzinfo=TZ)
PERIOD_END = None  # paper runs indefinitely; use --report for a snapshot
SL_PCT = 12.0                  # stop loss = -12% from entry
TP_MIN, TP_MAX = 15.0, 60.0    # per-coin TP range
VOTES_NEEDED = 7
VETO_HOURS = 24
REENTRY_HOURS = 6
CANDLE = 900                   # 15-minute candle (seconds); TP/SL only on a new bucket
MIN_LIQ = 50_000
RUG_TTL = 45 * 60              # RugCheck cache per mint (45 min)
DISC_TTL = 180                 # DexScreener discovery address-list cache (3 min)
DISC_CACHE = os.path.join(BASE, "discover_cache.json")
LIVE_JSON = os.path.join(BASE, "live.json")
LIVE_JSON2 = os.path.join(BASE, "live", "live.json")
_backoff_until = 0.0
MAX_CANDS = 8
UA = {"User-Agent": "meme-desk-paper/1.0", "Accept": "application/json"}
STABLE = {"SOL", "WSOL", "USDC", "USDT", "USDS", "PYUSD", "JITOSOL", "MSOL", "BSOL", "JUPSOL", "USD1", "EURC"}
SOL_MINT = "So11111111111111111111111111111111111111112"
# vote order is fixed; RUG SHIELD always votes last
AGENTS = ["NEW PAIRS", "VOLUME SPIKE", "WHALE TRACKER", "HOLDER CHECK", "ENTRY TIMER", "SIZER", "MOMENTUM/TREND", "TAKE PROFIT", "STOP GUARD", "RUG SHIELD"]

def now(): return datetime.now(TZ)
def iso(d=None):
    d = d or now()
    return d.strftime("%Y-%m-%dT%H:%M:%S") + "+02:00"
def fnum(x, d=0.0):
    try:
        return float(x) if x is not None else d
    except Exception:
        return d

def log(msg):
    with open(LOGF, "a") as f:
        f.write(f"{iso()} {msg}\n")

# ---------------------------------------------------------------- http
class HttpErr(Exception):
    def __init__(self, msg, transient=True):
        super().__init__(msg); self.transient = transient

def in_backoff():
    return time.time() < _backoff_until

def set_backoff(seconds, why="429"):
    global _backoff_until
    _backoff_until = max(_backoff_until, time.time() + seconds)
    log(f"API backoff {seconds:.0f}s ({why})")

def http_json(url, tries=2, timeout=12):
    if in_backoff():
        raise HttpErr("backoff", transient=True)
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            last = HttpErr(f"HTTP {e.code}", transient=e.code in (429, 500, 502, 503, 504))
            if e.code == 404:
                raise HttpErr("HTTP 404", transient=False)
            if e.code == 429:
                ra = 30.0
                try:
                    ra = float(e.headers.get("Retry-After") or 30)
                except Exception:
                    pass
                set_backoff(min(max(ra, 20), 90), "HTTP 429")
                raise last
            if i + 1 < tries:
                time.sleep(min(0.8 * (i + 1), 2))
        except Exception as e:
            last = HttpErr(f"{type(e).__name__}", transient=True)
            if i + 1 < tries:
                time.sleep(min(0.6 * (i + 1), 2))
    raise last

def safe(url, default=None, tries=2, timeout=12):
    try:
        return http_json(url, tries=tries, timeout=timeout)
    except HttpErr as e:
        log(f"API fail {url[:90]} -> {e}")
        return default


# ---------------------------------------------------------------- Jupiter quote shadow (read-only; never changes paper decisions/fills)
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
JUP_QUOTE = "https://lite-api.jup.ag/swap/v1/quote"
JUP_TOKENS = "https://lite-api.jup.ag/tokens/v2/search?query="
QUOTES = os.path.join(BASE, "quotes.jsonl")
_DEC_CACHE = {}

def _jget(url, timeout=5):
    req = urllib.request.Request(url, headers={"User-Agent": "deeppink-paper-shadow", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))

def _decimals(mint):
    if mint == USDC_MINT: return 6
    if mint in _DEC_CACHE: return _DEC_CACHE[mint]
    d = _jget(JUP_TOKENS + mint, timeout=5)
    for x in d if isinstance(d, list) else []:
        if x.get("id") == mint and x.get("decimals") is not None:
            _DEC_CACHE[mint] = int(x["decimals"]); return _DEC_CACHE[mint]
    raise ValueError("decimals unknown")

def _read_quotes():
    out = []
    try:
        with open(QUOTES) as f:
            for l in f:
                l = l.strip()
                if l:
                    try: out.append(json.loads(l))
                    except Exception: pass
    except FileNotFoundError:
        pass
    return out

def shadow_quote(side, symbol, mint, paper_price, usd_size=None, tokens=None, kind="fill", paper_fill=None):
    """Fetch a Jupiter quote mirroring a paper fill and append to quotes.jsonl.
    BUY: USDC -> token for the paper buy size. SELL: token -> USDC for the position's tokens.
    Never raises; never touches the ledger or any trading decision."""
    rec = {"t": iso(), "t_ist": datetime.now(timezone(timedelta(hours=3))).isoformat(timespec="seconds"), "kind": kind,
           "side": side, "symbol": symbol, "mint": mint, "paper_price": paper_price, "paper_fill": paper_fill,
           "usd_size": round(usd_size, 4) if usd_size is not None else None,
           "tokens": tokens, "route_ok": False, "quote_price": None, "slip_vs_paper_pct": None,
           "slip_vs_paper_fill_pct": None, "price_impact_pct": None, "dexes": [],
           "network_fee": "not measured", "endpoint": JUP_QUOTE, "error": None}
    try:
        dec = _decimals(mint)
        if side == "BUY":
            amount = int(round(usd_size * 1e6))
            q = _jget(f"{JUP_QUOTE}?inputMint={USDC_MINT}&outputMint={mint}&amount={amount}&slippageBps=50")
        else:
            amount = int(round(tokens * (10 ** dec)))
            q = _jget(f"{JUP_QUOTE}?inputMint={mint}&outputMint={USDC_MINT}&amount={amount}&slippageBps=50")
        if not isinstance(q, dict) or not q.get("outAmount") or not q.get("routePlan"):
            rec["error"] = (q or {}).get("error") if isinstance(q, dict) else "no route"
            rec["error"] = str(rec["error"] or "no route")[:160]
        else:
            in_ui = int(q["inAmount"]) / (10 ** (6 if side == "BUY" else dec))
            out_ui = int(q["outAmount"]) / (10 ** (dec if side == "BUY" else 6))
            qp = (in_ui / out_ui) if side == "BUY" else (out_ui / in_ui)
            rec["route_ok"] = True
            rec["quote_price"] = qp
            rec["in_ui"], rec["out_ui"] = in_ui, out_ui
            # positive = live quote worse than paper (pay more on buy / receive less on sell)
            if paper_price:
                rec["slip_vs_paper_pct"] = round(((qp / paper_price - 1) if side == "BUY" else (1 - qp / paper_price)) * 100, 3)
            if paper_fill:
                rec["slip_vs_paper_fill_pct"] = round(((qp / paper_fill - 1) if side == "BUY" else (1 - qp / paper_fill)) * 100, 3)
            try: rec["price_impact_pct"] = round(float(q.get("priceImpactPct") or 0) * 100, 4)
            except Exception: pass
            rec["dexes"] = [r.get("swapInfo", {}).get("label") for r in q.get("routePlan") or []]
    except Exception as e:
        rec["error"] = f"{type(e).__name__}: {e}"[:160]
    try:
        with open(QUOTES, "a") as f:
            f.write(json.dumps(rec) + "\n")
    except Exception as e:
        log(f"quotes.jsonl write failed: {e}")
    log(f"QUOTE-SHADOW {kind} {side} {symbol} route_ok={rec['route_ok']} paper={paper_price:.8g} quote={rec['quote_price'] if rec['quote_price'] is None else format(rec['quote_price'], '.8g')} slip={rec['slip_vs_paper_pct']} impact={rec['price_impact_pct']} dexes={','.join(d for d in rec['dexes'] if d)} err={rec['error']}")
    return rec

def live_cost_summary():
    qs = _read_quotes()
    fills = [q for q in qs if q.get("kind") == "fill"]
    ok = [q for q in fills if q.get("route_ok") and q.get("slip_vs_paper_pct") is not None]
    slips = [q["slip_vs_paper_pct"] for q in ok]
    return {"shadowed_fills": len(fills), "routes_ok": len(ok),
            "avg_slip_pct": round(sum(slips) / len(slips), 3) if slips else None,
            "worst_slip_pct": round(max(slips), 3) if slips else None,
            "route_failures": sum(1 for q in fills if not q.get("route_ok")),
            "test_quotes": sum(1 for q in qs if q.get("kind") == "test"),
            "last": (qs[-1] if qs else None)}

def quote_test():
    """One-off shadow quote for each open position (token -> USDC), logged as kind=test. No trading."""
    led = load_ledger()
    for pos in led["positions"]:
        shadow_quote("SELL", pos["symbol"], pos["mint"], pos["last_price"], usd_size=pos["cost_usd"],
                     tokens=pos["tokens"], kind="test", paper_fill=fills_sell(pos["last_price"]))
    lc = live_cost_summary()
    for path in (DESK, LIVE_JSON, LIVE_JSON2):
        try:
            with open(path) as f: d = json.load(f)
            d["live_cost"] = lc
            save_json(path, d)
        except Exception:
            pass

# ---------------------------------------------------------------- state
def new_ledger():
    return {"version": 2, "mode": "PAPER", "start_balance": START_BAL, "cash": START_BAL,
            "positions": [], "closed": [], "vetoes": {}, "cooldown": {}, "halted": False,
            "equity_curve": [], "liq_hist": {}, "rug_cache": {}, "cycles": 0,
            "final_report_done": False, "names": {}, "created": iso()}

def load_ledger():
    if os.path.exists(LEDGER):
        try:
            with open(LEDGER) as f:
                return json.load(f)
        except Exception as e:
            os.replace(LEDGER, LEDGER + f".corrupt.{int(time.time())}")
            log(f"ledger corrupt, moved aside: {e}")
    return new_ledger()

def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1)
    os.replace(tmp, path)

# ---------------------------------------------------------------- market data
def pair_ok(p):
    return isinstance(p, dict) and p.get("chainId") == "solana" and p.get("baseToken", {}).get("address") and fnum(p.get("priceUsd")) > 0

def best_pairs(pairs):
    """one best (highest liquidity) pair per base token"""
    out = {}
    for p in pairs:
        if not pair_ok(p): continue
        a = p["baseToken"]["address"]
        if p.get("quoteToken", {}).get("address") not in (SOL_MINT, "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"):
            continue
        if a not in out or fnum(p.get("liquidity", {}).get("usd")) > fnum(out[a].get("liquidity", {}).get("usd")):
            out[a] = p
    return out

def fetch_pairs_for(addrs):
    """Fresh DexScreener prices for up to 90 mints (3 batched calls). No inter-call sleep; abort on 429 backoff."""
    res = []
    addrs = list(dict.fromkeys([a for a in addrs if a]))[:90]
    for i in range(0, len(addrs), 30):
        if in_backoff():
            break
        d = safe("https://api.dexscreener.com/latest/dex/tokens/" + ",".join(addrs[i:i + 30]), tries=2, timeout=10)
        if d and isinstance(d.get("pairs"), list):
            res += d["pairs"]
    return res

def _load_disc_cache():
    try:
        with open(DISC_CACHE) as f:
            return json.load(f)
    except Exception:
        return None

def discover(extra_addrs=None):
    """returns (pairs list, ok flag). Address list is cached a few minutes; prices are always refreshed."""
    extra = list(extra_addrs or [])
    cache = _load_disc_cache() or {}
    ts = time.time()
    addrs, ok = list(cache.get("addrs") or []), bool(cache.get("ok"))
    if not addrs or ts - cache.get("ts", 0) >= DISC_TTL:
        addrs, direct, ok = [], [], False
        urls = [
            "https://api.dexscreener.com/token-boosts/latest/v1",
            "https://api.dexscreener.com/token-boosts/top/v1",
            "https://api.dexscreener.com/token-profiles/latest/v1",
        ] + [
            "https://api.dexscreener.com/latest/dex/search?q=" + urllib.request.quote(q)
            for q in ("pump", "pumpswap", "meme", "dog", "cat", "pepe", "sol memecoin")
        ]
        def one(u):
            return u, safe(u, tries=1, timeout=8)
        if not in_backoff():
            with ThreadPoolExecutor(max_workers=4) as ex:
                for fut in as_completed([ex.submit(one, u) for u in urls]):
                    u, d = fut.result()
                    if isinstance(d, list):
                        ok = True
                        addrs += [x["tokenAddress"] for x in d if isinstance(x, dict) and x.get("chainId") == "solana" and x.get("tokenAddress")]
                    elif isinstance(d, dict) and isinstance(d.get("pairs"), list):
                        ok = True
                        addrs += [
                            (p.get("baseToken") or {}).get("address")
                            for p in d["pairs"]
                            if isinstance(p, dict) and p.get("chainId") == "solana"
                        ]
        addrs = list(dict.fromkeys([a for a in addrs if a]))[:90]
        if addrs:
            save_json(DISC_CACHE, {"ts": ts, "ok": ok, "addrs": addrs})
        elif cache.get("addrs"):
            addrs, ok = cache["addrs"], cache.get("ok", False)
    pairs = fetch_pairs_for(list(dict.fromkeys(extra + addrs)))
    return pairs, ok or bool(pairs)

# ---------------------------------------------------------------- RugCheck (Rug Shield data)
def rugcheck(mint, pair_addr=None):
    """returns dict(ok, transient, gates{name:(pass,txt)}, rugged)"""
    try:
        d = http_json(f"https://api.rugcheck.xyz/v1/tokens/{mint}/report", tries=2, timeout=25)
    except HttpErr as e:
        return {"ok": False, "transient": e.transient, "err": str(e)}
    try:
        tok = d.get("token") or {}
        supply = fnum(tok.get("supply"))
        markets = d.get("markets") or []
        # LP locked/burned
        lps = []
        for m in markets:
            lp = m.get("lp") or {}
            if lp.get("lpLockedPct") is not None:
                lps.append((m.get("pubkey") == pair_addr, fnum(lp.get("lpLockedPct"))))
        lp_pct = None
        if lps:
            match = [v for isp, v in lps if isp]
            lp_pct = match[0] if match else max(v for _, v in lps)
        if lp_pct is None:
            s = safe(f"https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary", tries=1)
            if s and s.get("lpLockedPct") is not None: lp_pct = fnum(s["lpLockedPct"])
        # dev %
        creator = d.get("creator")
        dev = 0.0
        if supply > 0:
            dev = fnum(d.get("creatorBalance")) / supply * 100
        pools = set()
        for m in markets:
            for k in ("pubkey", "liquidityA", "liquidityB"):
                if m.get(k): pools.add(m[k])
            for k in ("liquidityAAccount", "liquidityBAccount"):
                o = (m.get(k) or {}).get("owner")
                if o: pools.add(o)
        for a, info in (d.get("knownAccounts") or {}).items():
            if (info or {}).get("type") in ("AMM", "LOCKER", "BURN"): pools.add(a)
        holders = d.get("topHolders") or []
        top = []
        for h in holders:
            if h.get("address") in pools or h.get("owner") in pools: continue
            top.append(fnum(h.get("pct")))
            if creator and (h.get("owner") == creator or h.get("address") == creator):
                dev = max(dev, fnum(h.get("pct")))
        top10 = sum(sorted(top, reverse=True)[:10]) if holders else None
        mint_auth = d.get("mintAuthority", tok.get("mintAuthority"))
        frz_auth = d.get("freezeAuthority", tok.get("freezeAuthority"))
        have_auth = "token" in d
        g = {}
        g["LP"] = (lp_pct is not None and lp_pct >= 90, f"LP {lp_pct:.0f}%" if lp_pct is not None else "LP ?")
        g["DEV"] = (supply > 0 and dev <= 3.0, f"dev {dev:.1f}%")
        g["TOP10"] = (top10 is not None and top10 <= 30.0, f"top10 {top10:.0f}%" if top10 is not None else "top10 ?")
        g["MINT"] = (have_auth and mint_auth is None, "mint off" if mint_auth is None and have_auth else "mint ON")
        g["FRZ"] = (have_auth and frz_auth is None, "frz off" if frz_auth is None and have_auth else "frz ON")
        return {"ok": True, "transient": False, "gates": g, "rugged": bool(d.get("rugged")),
                "holders": int(fnum(d.get("totalHolders"))), "top1": max(top) if top else None,
                "mint_auth": mint_auth, "frz_auth": frz_auth}
    except Exception as e:
        return {"ok": False, "transient": False, "err": f"parse {type(e).__name__}"}

def cached_rug(led, mint, pair_addr=None):
    """Reuse a RugCheck report for RUG_TTL seconds. Vetoed mints should be skipped by the caller."""
    ts = time.time()
    cache = (led.get("rug_cache") or {}).get(mint)
    if cache and ts - cache.get("ts", 0) < RUG_TTL:
        return cache["rc"]
    rc = rugcheck(mint, pair_addr)
    ttl_ts = ts
    if not rc.get("ok") and rc.get("transient"):
        ttl_ts = ts - (RUG_TTL - 120)  # keep a short 2-min cache so a 429 is not retried every cycle
    led.setdefault("rug_cache", {})[mint] = {"ts": ttl_ts, "rc": rc}
    return rc

# ---------------------------------------------------------------- crew (10 agents, none can trade)
def fit(name_short, detail, vote):
    v = "YES" if vote else "NO"
    room = 22 - len(v) - 1
    body = f"{name_short} {detail}".strip()
    return (body[:room] + " " + v)[:22]

def age_hours(p):
    c = fnum(p.get("pairCreatedAt"))
    return (time.time() * 1000 - c) / 3.6e6 if c else 0.0

def pc(p, k): return fnum((p.get("priceChange") or {}).get(k))
def vol(p, k): return fnum((p.get("volume") or {}).get(k))
def liq(p): return fnum((p.get("liquidity") or {}).get("usd"))
def fdvv(p): return fnum(p.get("fdv")) or fnum(p.get("marketCap"))
def tx(p, k):
    t = (p.get("txns") or {}).get(k) or {}
    return fnum(t.get("buys")), fnum(t.get("sells"))

def a_newpairs(p, ctx):          # NEW PAIRS: pair old enough to be past the first-hour rug window, not ancient
    h = age_hours(p)
    return (4 <= h <= 24 * 30), (f"{h:.0f}h old" if h < 72 else f"{h/24:.0f}d old")
def a_volspike(p, ctx):          # VOLUME SPIKE: last hour vs the 24h hourly average
    h1, h24 = vol(p, "h1"), vol(p, "h24")
    r = h1 / (h24 / 24) if h24 > 0 else 0
    return (r >= 1.3 and h24 >= 100_000), f"x{r:.1f} ${h24/1e3:.0f}k"
def a_whale(p, ctx):             # WHALE TRACKER: buy pressure + average ticket size
    b, s = tx(p, "h1"); b5, s5 = tx(p, "m5")
    r = b / s if s else (2.0 if b else 0)
    avg = vol(p, "h1") / (b + s) if (b + s) else 0
    return (r >= 1.1 and avg >= 100 and b5 >= s5 * 0.8), f"b/s{r:.2f} ${avg:.0f}"
def a_holders(p, ctx):           # HOLDER CHECK: enough holders, no huge single wallet (pools excluded)
    rc = ctx.get("rc") or {}
    if not rc.get("ok"): return False, "no data"
    n, t1 = rc.get("holders", 0), rc.get("top1")
    cnt = f"{n/1000:.1f}k" if n >= 1000 else str(n)
    return (n >= 300 and (t1 is None or t1 <= 10)), f"{cnt} t1 {t1 if t1 is not None else 0:.0f}%"
def a_entry(p, ctx):             # ENTRY TIMER: do not chase; short-term flow must not be rolling over
    h1, m5 = pc(p, "h1"), pc(p, "m5")
    return (2 <= h1 <= 120 and m5 > -3), f"h1{h1:+.0f}% m5{m5:+.0f}%"
def a_sizer(p, ctx):             # SIZER: can a ~$25 position enter/exit cleanly (liquidity depth vs FDV)
    l, f = liq(p), fdvv(p)
    ratio = l / f if f else 0
    return (l >= 60_000 and ratio >= 0.04), f"${l/1e3:.0f}k {ratio*100:.0f}%fdv"
def a_trend(p, ctx):             # MOMENTUM/TREND: 1h and 6h both up, 24h not collapsing
    h1, h6, h24 = pc(p, "h1"), pc(p, "h6"), pc(p, "h24")
    return (h1 > 0 and h6 > 0 and h24 > -30), f"1h{h1:+.0f} 6h{h6:+.0f}"
def a_takeprofit(p, ctx):        # TAKE PROFIT: enough movement to reach a TP, but not a frenzy
    h1, h6 = abs(pc(p, "h1")), abs(pc(p, "h6"))
    return (h6 / 6 >= 1 and h1 <= 40 and h6 <= 150), f"1h{h1:.0f}% 6h{h6:.0f}%"
def a_stopguard(p, ctx):         # STOP GUARD: liquidity not draining, healthy liq/FDV, no dump in 6h
    l, f = liq(p), fdvv(p)
    prev = ctx.get("prev_liq")
    drop = (prev - l) / prev * 100 if prev else 0.0
    ratio = l / f if f else 0
    return (drop < 15 and ratio >= 0.03 and pc(p, "h6") > -35 and f <= 3e9), f"dLiq{-drop:+.0f}% L/F{ratio*100:.0f}"

CREW = [("NEW", a_newpairs), ("VOL", a_volspike), ("WHL", a_whale), ("HLD", a_holders), ("ENT", a_entry),
        ("SIZ", a_sizer), ("MOM", a_trend), ("TP", a_takeprofit), ("STP", a_stopguard)]

def rug_shield_vote(rc, p):
    """Rug Shield (agent 10, votes last). All gates must pass; missing data -> NO."""
    if not rc or not rc.get("ok"):
        return False, "NO DATA", None
    if rc.get("rugged"):
        return False, "RUGGED", rc
    bad = [k for k, (ok, _) in rc["gates"].items() if not ok]
    if bad:
        first = rc["gates"][bad[0]][1]
        return False, first, rc
    return True, "all gates ok", rc

def run_crew(p, rc):
    ctx = {"prev_liq": p.get("_prev_liq"), "rc": rc}
    votes = []
    for (nm, fn), full in zip(CREW, AGENTS):
        try:
            v, det = fn(p, ctx)
        except Exception:
            v, det = False, "err"
        votes.append({"agent": full, "vote": bool(v), "msg": fit(nm, det, v)})
    v, det, _ = rug_shield_vote(rc, p)
    votes.append({"agent": "RUG SHIELD", "vote": bool(v), "msg": fit("RUG", det, v)})  # always last
    return votes

def prescore(p):
    l, v24 = liq(p), vol(p, "h24")
    h1b, h1s = tx(p, "h1")
    return math.log10(max(l, 1)) * 2 + math.log10(max(v24, 1)) + (h1b / max(h1s, 1)) + max(min(pc(p, "h1"), 40), -20) / 20

def tp_for(votes_yes, p):
    base = TP_MIN + (votes_yes - VOTES_NEEDED) / (10 - VOTES_NEEDED) * 20      # 15..35 by vote strength
    volb = min(25.0, abs(pc(p, "h6")) / 4 + abs(pc(p, "h1")) / 2)              # + up to 25 by volatility
    return round(max(TP_MIN, min(TP_MAX, base + volb)), 1)

# ---------------------------------------------------------------- portfolio helpers
def fills_buy(price): return price * (1 + FEE)
def fills_sell(price): return price * (1 - FEE)

def equity(led, prices):
    e = led["cash"]
    for pos in led["positions"]:
        e += pos["tokens"] * prices.get(pos["mint"], pos["last_price"])
    return e

def close_pos(led, pos, price, reason, tape, actions, forced_haircut=1.0):
    proceeds = pos["tokens"] * fills_sell(price) * forced_haircut
    pnl = proceeds - pos["cost_usd"]
    pnl_pct = pnl / pos["cost_usd"] * 100
    led["cash"] += proceeds
    led["positions"].remove(pos)
    led["closed"].append({"symbol": pos["symbol"], "mint": pos["mint"], "entry_time": pos["entry_time"],
        "exit_time": iso(), "entry_price": pos["entry_price"], "exit_price": price, "cost_usd": round(pos["cost_usd"], 4),
        "proceeds_usd": round(proceeds, 4), "pnl_usd": round(pnl, 4), "pnl_pct": round(pnl_pct, 2), "reason": reason})
    led["cooldown"][pos["mint"]] = iso(now() + timedelta(hours=REENTRY_HOURS))
    txt = f"SELL {pos['symbol']} @{price:.8g} size ${pos['cost_usd']:.2f} -> ${proceeds:.2f} PnL {pnl:+.2f} ({pnl_pct:+.1f}%) [{reason}]"
    actions.append(txt); tape.append({"t": iso(), "type": "SELL", "sym": pos["symbol"], "text": txt, "pnl": round(pnl, 2)})
    log(txt)
    shadow_quote("SELL", pos["symbol"], pos["mint"], price, usd_size=pos["cost_usd"], tokens=pos["tokens"],
                 kind="fill", paper_fill=fills_sell(price) * forced_haircut)
    return pnl

def purge_expired(d):
    t = now()
    for k in [k for k, v in d.items() if datetime.fromisoformat(v) <= t]:
        del d[k]

# ---------------------------------------------------------------- main cycle
def stop_all(led):
    tape, actions = [], []
    ms = [pos["mint"] for pos in led["positions"]]
    pairs = best_pairs(fetch_pairs_for(ms)) if ms else {}
    for pos in list(led["positions"]):
        p = pairs.get(pos["mint"])
        price = fnum(p.get("priceUsd")) if p else pos["last_price"]
        close_pos(led, pos, price, "STOP-ALL", tape, actions)
    led["halted"] = True
    led["halted_at"] = iso()
    log("STOP-ALL: all positions sold (paper); new buys BLOCKED until --resume")
    return tape, actions

def write_desk(led, cands, tape_new, prices, notes):
    tape_file = os.path.join(BASE, "tape.jsonl")
    with open(tape_file, "a") as f:
        for t in tape_new: f.write(json.dumps(t) + "\n")
    tape = []
    try:
        with open(tape_file) as f:
            tape = [json.loads(l) for l in f.readlines()[-120:]]
    except Exception: pass
    cutoff = now() - timedelta(hours=24)
    pts = [e for e in led["equity_curve"] if datetime.fromisoformat(e["t"]) >= cutoff] or led["equity_curve"][-1:]
    eq = equity(led, prices)
    lead = cands[0] if cands else None
    desk = {"updated": iso(), "tz": "Africa/Maputo (UTC+2)", "mode": "PAPER", "start_balance": START_BAL,
        "equity": round(eq, 2), "cash": round(led["cash"], 2), "pnl_pct": round((eq / START_BAL - 1) * 100, 2),
        "halted": led.get("halted", False), "max_open": MAX_OPEN, "buy_pct": BUY_PCT, "period_start": iso(PERIOD_START), "period_end": None,
        "cycles": led["cycles"], "lead": lead, "candidates": cands,
        "ring_agents_order": AGENTS,
        "positions": [{"symbol": p["symbol"], "entry": p["entry_price"], "last": p["last_price"], "sl": p["sl_price"],
                       "tp": p["tp_price"], "tp_pct": p["tp_pct"], "size": round(p["cost_usd"], 2), "entry_time": p["entry_time"],
                       "gates": p.get("gates", ""), "vote_n": p.get("vote_n"), "hist": led.get("price_hist", {}).get(p["mint"], [])[-48:],
                       "pnl_pct": round((p["last_price"] * 0.99 * p["tokens"] / p["cost_usd"] - 1) * 100, 2)} for p in led["positions"]],
        "closed_count": len(led["closed"]), "wins": sum(1 for c in led["closed"] if c["pnl_usd"] > 0),
        "close_15m": bool(led.pop("_close_15m", False)),
        "vetoes": led["vetoes"], "veto_list": [{"symbol": led.get("names", {}).get(m, m[:6] + "…"), "mint": m, "until": u} for m, u in sorted(led["vetoes"].items(), key=lambda kv: kv[1])], "tape": tape[-60:], "equity_points": pts, "notes": notes, "live_cost": live_cost_summary()}
    save_json(DESK, desk)
    write_live(desk, led)
    return desk

def _hm(t):
    return t[11:16] if isinstance(t, str) and len(t) >= 16 else (t or "")

def write_live(desk, led):
    """Refresh live.json from this cycle's mark-to-market data. No extra API calls."""
    prev = {}
    try:
        with open(LIVE_JSON) as f:
            prev = json.load(f)
    except Exception:
        try:
            with open(LIVE_JSON2) as f:
                prev = json.load(f)
        except Exception:
            prev = {}
    last_pnl = {t.get("sym"): t.get("pnl") for t in (prev.get("ticks") or [])}
    ticks = list(prev.get("ticks") or [])[-80:]
    tnow = desk.get("updated") or iso()
    pos_out = []
    for p in desk.get("positions") or []:
        # attach mint from ledger when the desk row doesn't carry it
        mint = p.get("mint")
        if not mint:
            for lp in led.get("positions") or []:
                if lp.get("symbol") == p.get("symbol"):
                    mint = lp.get("mint"); break
        row = dict(p)
        row["mint"] = mint
        try:
            row["mins"] = int((now() - datetime.fromisoformat(p["entry_time"])).total_seconds() // 60)
        except Exception:
            row["mins"] = p.get("mins") or 0
        pos_out.append(row)
        sym, pct = p.get("symbol"), fnum(p.get("pnl_pct"))
        prev_pct = last_pnl.get(sym)
        if prev_pct is None or abs(pct - fnum(prev_pct)) >= 0.3:
            ticks.append({"t": tnow, "type": "TICK", "sym": sym, "pnl": pct,
                          "text": f"tick ${sym} {pct:+.1f}%  {p.get('last'):.8g}"})
    ticks = ticks[-80:]
    # feed: cycle tape + ticks (newest last)
    feed = []
    for t in desk.get("tape") or []:
        x = t.get("text") or ""; typ = t.get("type"); k = None
        if typ == "BUY":
            k, x = "buy", x.replace("BUY ", "BOUGHT $", 1)
        elif typ == "SELL":
            k, x = "sell", x.replace("SELL ", "SOLD $", 1)
        elif typ == "STOP":
            k = "info"
        elif typ == "TICK":
            k = "tick"
        elif "VETO" in x or t.get("dec") == "VETO":
            k = "block"
            if not str(x).startswith("BLOCKED"):
                sym = t.get("sym") or (x.split(" ")[0] if x else "")
                x = f"BLOCKED ${sym} > VETO by RUG SHIELD"
        elif typ == "VOTE" and t.get("vote_n", 0) >= 6 and "BOUGHT" not in x:
            k = "check"
        if k:
            feed.append({"t": _hm(t.get("t", "")), "k": k, "x": x[:140], "ts": t.get("t", "")})
    for t in ticks:
        feed.append({"t": _hm(t.get("t", "")), "k": "tick", "x": t.get("text", "")[:140], "ts": t.get("t", "")})
    feed.sort(key=lambda r: r.get("ts") or "")
    live = {
        "updated": tnow, "source": "cycle", "ok": True,
        "tz": desk.get("tz"), "mode": "PAPER",
        "start_balance": desk.get("start_balance", START_BAL),
        "equity": desk.get("equity"), "cash": desk.get("cash"), "pnl_pct": desk.get("pnl_pct"),
        "halted": desk.get("halted", False),
        "max_open": desk.get("max_open", MAX_OPEN), "buy_pct": desk.get("buy_pct", BUY_PCT),
        "period_start": desk.get("period_start"), "period_end": desk.get("period_end"),
        "cycles": desk.get("cycles"), "lead": desk.get("lead"),
        "candidates": desk.get("candidates") or [],
        "ring_agents_order": desk.get("ring_agents_order") or AGENTS,
        "positions": pos_out,
        "closed_count": desk.get("closed_count", 0), "wins": desk.get("wins", 0),
        "veto_list": desk.get("veto_list") or [],
        "vetoCount": len(desk.get("veto_list") or desk.get("vetoes") or {}),
        "ticks": ticks, "tape": desk.get("tape") or [], "feed": feed[-60:],
        "equity_points": desk.get("equity_points") or [],
        "notes": desk.get("notes") or [],
        "close_15m": bool(desk.get("close_15m")),
        "live_cost": desk.get("live_cost") or live_cost_summary(),
    }
    save_json(LIVE_JSON, live)
    try:
        Path = __import__("pathlib").Path
        Path(LIVE_JSON2).parent.mkdir(parents=True, exist_ok=True)
        save_json(LIVE_JSON2, live)
    except Exception as e:
        log(f"live.json copy failed: {e}")

def cycle(led):

    t0 = now()
    ts = time.time()
    bucket = int(ts // CANDLE)
    close_15m = (int(ts) % CANDLE) < 20   # first seconds after :00/:15/:30/:45 — TP/SL evaluated here
    tape, actions, notes = [], [], []
    if close_15m:
        notes.append("15m close cycle — TP/SL evaluated on this print")
    led["cycles"] += 1
    purge_expired(led["vetoes"]); purge_expired(led["cooldown"])
    in_period = True   # PAPER, no auto end
    ended = False

    # --- data
    held_mints = [p["mint"] for p in led["positions"]]
    disc, disc_ok = discover(extra_addrs=held_mints)
    all_pairs = best_pairs(disc)
    if not disc_ok: notes.append("DexScreener discovery failed - no new buys this cycle")
    prices = {}

    # --- mark open positions + exits
    for pos in list(led["positions"]):
        p = all_pairs.get(pos["mint"])
        if not p:
            pos["misses"] = pos.get("misses", 0) + 1
            notes.append(f"{pos['symbol']}: no price ({pos['misses']})")
            if pos["misses"] >= 3:
                close_pos(led, pos, pos["last_price"], "NO DATA FORCED EXIT (50% haircut)", tape, actions, forced_haircut=0.5)
                led["vetoes"][pos["mint"]] = iso(now() + timedelta(hours=VETO_HOURS))
            continue
        pos["misses"] = 0
        price = fnum(p.get("priceUsd")); l = liq(p)
        prev_l = pos.get("last_liq") or pos["entry_liq"]
        pos["last_price"] = price; prices[pos["mint"]] = price
        pos["high_price"] = max(pos.get("high_price", price), price)
        # rug-guard forced exit (liquidity collapse / authority flags) - may fire on ANY cycle
        rc = cached_rug(led, pos["mint"], p.get("pairAddress"))
        rug_reason = None
        if l < prev_l * 0.70: rug_reason = f"LIQ DROP {prev_l/1e3:.0f}k->{l/1e3:.0f}k"
        elif l < pos["entry_liq"] * 0.5: rug_reason = f"LIQ -50% vs entry"
        elif l < 20_000: rug_reason = f"LIQ<20k"
        elif rc.get("ok") and (rc.get("rugged") or rc.get("mint_auth") or rc.get("frz_auth")): rug_reason = "RUGCHECK FLAG"
        pos["last_liq"] = l
        if rug_reason:
            close_pos(led, pos, price, "RUG-GUARD " + rug_reason, tape, actions)
            led["vetoes"][pos["mint"]] = iso(now() + timedelta(hours=VETO_HOURS))
            continue
        # 15m-close evaluation: sample counts as the close of a new candle
        if bucket > pos.get("last_bucket", 0):
            pos["last_bucket"] = bucket
            if price >= pos["tp_price"]:
                close_pos(led, pos, price, f"TP +{pos['tp_pct']:.0f}% 15m close", tape, actions)
                continue
            if price <= pos["sl_price"]:
                close_pos(led, pos, price, f"SL -{SL_PCT:.0f}% 15m close", tape, actions)
                continue
            # stop may only be raised: halfway to TP -> stop to breakeven
            half = pos["entry_price"] * (1 + pos["tp_pct"] / 200)
            if price >= half and pos["sl_price"] < pos["entry_price"]:
                old = pos["sl_price"]; pos["sl_price"] = pos["entry_price"]
                txt = f"STOP RAISED {pos['symbol']} {old:.8g} -> {pos['sl_price']:.8g} (breakeven)"
                tape.append({"t": iso(), "type": "STOP", "sym": pos["symbol"], "text": txt}); log(txt)

    # period ended -> flatten and final report
    # --- candidates
    cands_out = []
    can_buy = (not led["halted"]) and disc_ok
    if led["halted"]: notes.append("HALTED (--stop-all): buys blocked until --resume")
    held = {p["mint"] for p in led["positions"]}
    pool = []
    for a, p in all_pairs.items():
        sym = p["baseToken"].get("symbol", "?")
        if sym.upper() in STABLE or a in held: continue
        if liq(p) < MIN_LIQ or vol(p, "h24") < 50_000 or fdvv(p) <= 0 or fdvv(p) > 3e9: continue
        # remember liquidity history to catch sudden drops
        h = led["liq_hist"].get(a)
        p["_prev_liq"] = h["liq"] if h and ts - h["ts"] < 6 * 3600 else None
        led["liq_hist"][a] = {"liq": liq(p), "ts": ts}
        if a in led["vetoes"]: continue
        if a in led["cooldown"]: continue
        pool.append(p)
    # keep liq_hist small
    for a in [a for a, h in led["liq_hist"].items() if ts - h["ts"] > 12 * 3600]: del led["liq_hist"][a]
    for a in [a for a, h in led["rug_cache"].items() if ts - h["ts"] > 6 * 3600]: del led["rug_cache"][a]
    pool.sort(key=prescore, reverse=True)
    pool = pool[:MAX_CANDS]

    for p in pool:
        a = p["baseToken"]["address"]; sym = p["baseToken"].get("symbol", "?")
        rc = cached_rug(led, a, p.get("pairAddress"))
        ph = led.setdefault("price_hist", {}).setdefault(a, [])
        ph.append([int(ts), fnum(p.get("priceUsd"))]); del ph[:-96]
        votes = run_crew(p, rc)                                  # fixed order, RUG SHIELD last
        yes = sum(1 for v in votes if v["vote"])
        rs_no = not votes[-1]["vote"]
        decision, why = "NO BUY", ""
        if rs_no:
            decision = "VETO"
            led["vetoes"][a] = iso(now() + timedelta(hours=VETO_HOURS))
            if not rc.get("ok"):
                why = "Rug Shield NO (no data) -> skip 24h"
            else:
                why = "Rug Shield NO -> skip 24h"
        elif yes < VOTES_NEEDED:
            why = f"need {VOTES_NEEDED}"
        else:
            decision, why = "BUY-OK", "7+ YES, Rug Shield YES"
        led.setdefault("names", {})[a] = sym
        pr = fnum(p.get("priceUsd"))
        spark = [pr / (1 + pc(p, k) / 100) if pc(p, k) > -99 else pr for k in ("h24", "h6", "h1", "m5")] + [pr]
        gtxt = " | ".join(t for _, (_, t) in rc["gates"].items()) if rc.get("ok") else "no RugCheck data"
        c = {"spark": spark, "hist": ph[-48:], "gates": gtxt, "symbol": sym, "mint": a, "price": fnum(p.get("priceUsd")), "liq": liq(p), "fdv": fdvv(p),
             "pair": p.get("pairAddress"), "url": p.get("url"), "vote_n": yes, "votes": votes,
             "decision": decision, "why": why, "_p": p}
        cands_out.append(c)

    cands_out.sort(key=lambda c: (c["vote_n"], prescore(c["_p"])), reverse=True)

    # --- entries
    for c in cands_out:
        if c["decision"] != "BUY-OK": continue
        p = c["_p"]
        if not can_buy: c["decision"], c["why"] = "BLOCKED", "buys not allowed now"; continue
        if len(led["positions"]) >= MAX_OPEN: c["decision"], c["why"] = "FULL", f"{MAX_OPEN} positions open"; continue
        prices_now = dict(prices)
        eq = equity(led, prices_now)
        size = min(eq * BUY_PCT, led["cash"])
        if size < 1.0: c["decision"], c["why"] = "NO CASH", "cash < $1"; continue
        price = c["price"]; tokens = size / fills_buy(price)
        tp_pct = tp_for(c["vote_n"], p)
        pos = {"symbol": c["symbol"], "mint": c["mint"], "pair": c["pair"], "entry_price": price,
               "entry_fill": fills_buy(price), "tokens": tokens, "cost_usd": size, "entry_time": iso(),
               "entry_liq": c["liq"], "last_liq": c["liq"], "last_price": price, "high_price": price,
               "sl_pct": SL_PCT, "tp_pct": tp_pct, "sl_price": price * (1 - SL_PCT / 100),
               "tp_price": price * (1 + tp_pct / 100), "last_bucket": bucket, "misses": 0,
               "vote_n": c["vote_n"], "gates": c["gates"]}
        led["cash"] -= size
        led["positions"].append(pos); prices[c["mint"]] = price
        txt = f"BUY {c['symbol']} @{price:.8g} size ${size:.2f} VOTE {c['vote_n']}/10 SL -{SL_PCT:.0f}% TP +{tp_pct:.0f}%"
        actions.append(txt); tape.append({"t": iso(), "type": "BUY", "sym": c["symbol"], "text": txt}); log(txt)
        shadow_quote("BUY", c["symbol"], c["mint"], price, usd_size=size, tokens=tokens,
                     kind="fill", paper_fill=fills_buy(price))
        c["decision"], c["why"] = "BOUGHT", f"TP +{tp_pct:.0f}% SL -{SL_PCT:.0f}%"

    # tape of every result
    for c in cands_out:
        if c["decision"] == "VETO":
            ttxt = f"BLOCKED ${c['symbol']} {c['vote_n']}/10 > VETO by RUG SHIELD ({c['votes'][-1]['msg'][:-3].strip()}), skip 24h"
        else:
            ttxt = f"${c['symbol']} VOTE {c['vote_n']}/10 {c['decision']} {c['why']}".strip()
        tape.append({"t": iso(), "type": "VOTE", "sym": c["symbol"], "vote_n": c["vote_n"], "dec": c["decision"], "text": ttxt})
        log(f"VOTE {c['symbol']} {c['vote_n']}/10 {c['decision']} {c['why']} :: " + " | ".join(v["msg"] for v in c["votes"]))

    for pos in led["positions"]: prices.setdefault(pos["mint"], pos["last_price"])
    eq = equity(led, prices)
    led["_close_15m"] = close_15m
    led["equity_curve"].append({"t": iso(), "equity": round(eq, 4)})
    led["equity_curve"] = led["equity_curve"][-4000:]
    for pos in led["positions"]:   # keep price history of open positions too
        ph = led.setdefault("price_hist", {}).setdefault(pos["mint"], [])
        if not ph or ph[-1][0] != int(ts): ph.append([int(ts), pos["last_price"]]); del ph[:-96]
    for m in [m for m, h in led.get("price_hist", {}).items() if h and ts - h[-1][0] > 12 * 3600]: del led["price_hist"][m]
    for c in cands_out: c.pop("_p", None)
    return t0, tape, actions, notes, cands_out, prices, eq

def summarize(led, t0, actions, notes, cands, prices, eq):
    L = []
    L.append(f"=== MEME DESK [PAPER] {t0.strftime('%Y-%m-%d %H:%M')} Maputo (UTC+2) | cycle #{led['cycles']} ===")
    if cands:
        lead = cands[0]
        L.append(f"-- 10 AGENT MESSAGES (lead: {lead['symbol']}, <=22 chars) --")
        for i, v in enumerate(lead["votes"], 1):
            L.append(f"{i:>2}. {v['agent']:<10} | {v['msg']}   ({len(v['msg'])})")
        L.append("-- CANDIDATES --")
        for c in cands:
            L.append(f"{c['symbol']:<10} VOTE {c['vote_n']}/10  liq ${c['liq']/1e3:.0f}k  {c['decision']} {c['why']}")
    else:
        L.append("-- 10 AGENT MESSAGES --")
        L.append("no candidate passed liquidity/volume filters this cycle (agents idle)")
    L.append("-- ACTIONS --")
    L += actions or ["none"]
    for n in notes: L.append("note: " + n)
    pnl = eq - START_BAL
    L.append(f"-- EQUITY ${eq:.2f} vs ${START_BAL:.2f} start ({pnl:+.2f}, {pnl/START_BAL*100:+.2f}%) | cash ${led['cash']:.2f} --")
    L.append("-- OPEN POSITIONS --")
    if led["positions"]:
        for p in led["positions"]:
            val = p["tokens"] * p["last_price"]
            L.append(f"{p['symbol']} entry {p['entry_price']:.8g} now {p['last_price']:.8g} size ${p['cost_usd']:.2f} value ${val:.2f} "
                     f"SL {p['sl_price']:.8g} TP {p['tp_price']:.8g} (+{p['tp_pct']:.0f}%)")
    else:
        L.append("none")
    cl = led["closed"]
    L.append(f"closed trades: {len(cl)} | wins: {sum(1 for c in cl if c['pnl_usd']>0)} | realized PnL: {sum(c['pnl_usd'] for c in cl):+.2f}")
    L.append(f"ACTIONS={len(actions)}")
    return "\n".join(L)


def print_report(led):
    """Snapshot report only — does not trade, flatten, or halt."""
    prices = {p["mint"]: p.get("last_price", p.get("entry_price")) for p in led.get("positions") or []}
    eq = equity(led, prices)
    cl = led.get("closed") or []
    wins = sum(1 for c in cl if c.get("pnl_usd", 0) > 0)
    lines = [
        f"=== MEME DESK [PAPER] REPORT {now().strftime('%Y-%m-%d %H:%M')} Maputo (UTC+2) ===",
        f"mode: PAPER (indefinite — never LIVE) · cycles {led.get('cycles', 0)} · halted {led.get('halted', False)}",
        f"equity ${eq:.2f} vs ${START_BAL:.2f} start ({eq-START_BAL:+.2f}, {(eq/START_BAL-1)*100:+.2f}%) | cash ${led.get('cash', 0):.2f}",
        f"open {len(led.get('positions') or [])}/{MAX_OPEN}",
    ]
    for p in led.get("positions") or []:
        val = p["tokens"] * prices.get(p["mint"], p.get("last_price", 0))
        lines.append(f"  {p['symbol']} entry {p['entry_price']:.8g} now {p.get('last_price', 0):.8g} size ${p['cost_usd']:.2f} value ${val:.2f} SL {p['sl_price']:.8g} TP {p['tp_price']:.8g} (+{p['tp_pct']:.0f}%)")
    if not led.get("positions"):
        lines.append("  none")
    lines.append(f"closed trades: {len(cl)} | wins: {wins} | realized PnL: {sum(c.get('pnl_usd',0) for c in cl):+.2f}")
    for c in cl[-20:]:
        lines.append(f"  {c['symbol']} {c['pnl_usd']:+.2f} ({c['pnl_pct']:+.1f}%) {c['reason']}")
    lines.append("Ask the owner before any LIVE trading. This desk never trades live.")
    print("\n".join(lines))

def main():
    args = sys.argv[1:]
    if "--report" in args:
        print_report(load_ledger()); return
    if "--quote-test" in args:
        quote_test(); print("QUOTE-TEST done\nACTIONS=0"); return
    lockf = open(LOCK, "w")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another cycle is running; skipped\nACTIONS=0"); return
    led = load_ledger()
    if "--resume" in args:
        led["halted"] = False; save_json(LEDGER, led); log("RESUME: buys allowed again")
        print("RESUMED: new buys allowed again.\nACTIONS=0"); return
    if "--status" in args:
        eq = equity(led, {}); print(f"equity ${eq:.2f} cash ${led['cash']:.2f} open {len(led['positions'])} halted {led['halted']}\nACTIONS=0"); return
    if "--stop-all" in args:
        t0 = now()
        tape, actions = stop_all(led)
        eq = equity(led, {})
        led["equity_curve"].append({"t": iso(), "equity": round(eq, 4)})
        save_json(LEDGER, led)
        write_desk(led, [], tape, {}, ["STOP-ALL executed"])
        print(f"STOP-ALL (paper): sold {len(actions)} position(s); new buys BLOCKED until `cycle.py --resume`.")
        for a in actions: print(a)
        print(f"equity ${eq:.2f} vs $100\nACTIONS={len(actions)}"); return
    t_start = time.time()
    t0, tape, actions, notes, cands, prices, eq = cycle(led)
    close_flag = led.pop("_close_15m", False)
    save_json(LEDGER, led)
    led["_close_15m"] = close_flag
    write_desk(led, cands, tape, prices, notes)
    dur = time.time() - t_start
    out = summarize(led, t0, actions, notes, cands, prices, eq)
    print(out)
    print(f"DURATION={dur:.2f}s")
    log("SUMMARY equity=%.2f cash=%.2f open=%d actions=%d duration=%.2fs" % (eq, led["cash"], len(led["positions"]), len(actions), dur))

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        import traceback
        log("CYCLE ERROR " + traceback.format_exc().replace("\n", " | "))
        print(f"cycle error: {type(e).__name__}: {e}\nACTIONS=0")
        sys.exit(0)
