#!/usr/bin/env python3
# hunt.py — pip install mnemonic bip_utils requests
# Just run: python3 hunt.py
# Optional .env beside this file: TG_TOKEN=... TG_CHAT_ID=...
# Modes: milk | list | repeat | words | random | all
import os, sys, time, random, signal, argparse, threading, requests, traceback
from concurrent.futures import ThreadPoolExecutor
from mnemonic import Mnemonic
from bip_utils import Bip39SeedGenerator, Bip44, Bip44Coins, Bip44Changes

HERE = os.path.dirname(os.path.abspath(__file__))
CURFILE = os.path.join(HERE, "cursor.txt")


def load_env():
    p = os.path.join(HERE, ".env")
    if not os.path.exists(p):
        return
    for line in open(p):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip("'\""))


load_env()

MN = Mnemonic("english"); WORDS = MN.wordlist
P = {"BTC": 0, "ETH": 0, "BNB": 0}
C = {"tried": 0, "hits": 0, "big": 0, "err": 0, "lasterr": ""}
THRESH = 25.0
T0 = time.time()
LOCK = threading.Lock()
SEEN = set()
SEEN_MAX = 3_000_000
STOP = threading.Event()
DEBUG = False
ERR_SHOWN = 0
SUB = {"n": 0}
TG_TOKEN = os.getenv("TG_TOKEN"); TG_CHAT = os.getenv("TG_CHAT_ID")
MILK_START = 1659300000
MILK_END = 1704000000
_cursor = {"t": MILK_START}
TO = 4
ACTIVE = {}
REPICK = {}
LP = ThreadPoolExecutor(max_workers=16)

RPC = {
    "ETH": ["https://ethereum-rpc.publicnode.com", "https://eth.llamarpc.com",
            "https://cloudflare-eth.com"],
    "BNB": ["https://bsc-dataseed.binance.org", "https://bsc.publicnode.com",
            "https://1rpc.io/bnb"],
}
BTC_EP = ["https://mempool.space/api", "https://blockstream.info/api"]
ZERO = "0x0000000000000000000000000000000000000000"

HITS = open(os.path.join(HERE, "hits.txt"), "a")
ALL = open(os.path.join(HERE, "all.txt"), "a")
DEDUPE = False


def load_cursor():
    if os.path.exists(CURFILE):
        try:
            v = int(open(CURFILE).read().strip())
            if MILK_START <= v <= MILK_END:
                _cursor["t"] = v
        except Exception:
            pass


def save_cursor():
    try:
        open(CURFILE, "w").write(str(_cursor["t"]))
    except Exception:
        pass


def tg(msg, tmo=2):
    if not (TG_TOKEN and TG_CHAT):
        return
    try:
        requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                      json={"chat_id": TG_CHAT, "text": msg,
                            "disable_web_page_preview": True}, timeout=tmo)
    except Exception:
        pass


def prices():
    while True:
        try:
            d = requests.get("https://api.coingecko.com/api/v3/simple/price",
                params={"ids": "bitcoin,ethereum,binancecoin",
                        "vs_currencies": "usd"}, timeout=15).json()
            P["BTC"] = d["bitcoin"]["usd"]
            P["ETH"] = d["ethereum"]["usd"]
            P["BNB"] = d["binancecoin"]["usd"]
            return
        except Exception as e:
            print("price retry:", e)
            time.sleep(20)


class MT:
    def __init__(s, seed):
        s.m = [0] * 624; s.i = 624; s.m[0] = seed & 0xFFFFFFFF
        for i in range(1, 624):
            s.m[i] = (1812433253 * (s.m[i - 1] ^ (s.m[i - 1] >> 30)) + i) & 0xFFFFFFFF

    def n32(s):
        if s.i >= 624:
            for i in range(624):
                y = (s.m[i] & 0x80000000) + (s.m[(i + 1) % 624] & 0x7FFFFFFF)
                s.m[i] = s.m[(i + 397) % 624] ^ (y >> 1)
                if y & 1:
                    s.m[i] ^= 2567483615
            s.i = 0
        y = s.m[s.i]; s.i += 1
        y ^= y >> 11; y ^= (y << 7) & 2636928640
        y ^= (y << 15) & 4022730752; y ^= y >> 18
        return y & 0xFFFFFFFF


def milk(ts):
    return b"".join(MT(ts).n32().to_bytes(4, "big") for _ in range(4))


def derive(m, coin):
    s = Bip39SeedGenerator(m).Generate()
    return (Bip44.FromSeed(s, coin).Purpose().Coin().Account(0)
            .Change(Bip44Changes.CHAIN_EXT).AddressIndex(0).PublicKey().ToAddress())


def rpc(base, a):
    try:
        r = requests.post(base, json={"jsonrpc": "2.0", "id": 1,
            "method": "eth_getBalance", "params": [a, "latest"]}, timeout=TO)
        return int(r.json()["result"], 16) / 1e18
    except Exception as e:
        if DEBUG:
            print("\nRPC", base, repr(e))
        return None


def btc(a):
    for base in BTC_EP:
        try:
            j = requests.get(f"{base}/address/{a}", timeout=TO).json()
            c, s = j["chain_stats"], j["mempool_stats"]
            return ((c["funded_txo_sum"] - c["spent_txo_sum"]) +
                    (s["funded_txo_sum"] - s["spent_txo_sum"])) / 1e8
        except Exception as e:
            if DEBUG:
                print("\nBTC", base, repr(e))
    return None


def pick(chain):
    for base in RPC[chain]:
        if rpc(base, ZERO) is not None:
            ACTIVE[chain] = base
            return base
    return None


def chain_bal(chain, a):
    base = ACTIVE.get(chain)
    if base:
        v = rpc(base, a)
        if v is not None:
            return v
    if time.time() - REPICK.get(chain, 0) > 30:
        REPICK[chain] = time.time()
        b = pick(chain)
        if b:
            return rpc(b, a)
    return None


def status():
    el = time.time() - T0
    with LOCK:
        t, h, b, e, le, cur = (C["tried"], C["hits"], C["big"],
                               C["err"], C["lasterr"], _cursor["t"])
        backlog = SUB["n"] - t
    rate = t / el if el else 0
    pct = 100.0 * (cur - MILK_START) / (MILK_END - MILK_START)
    eta = (MILK_END - cur) / rate / 86400 if rate else 0
    sys.stdout.write(f"\r[{t} tried | {h} hits | >${THRESH:.0f}: {b} | err {e} | "
                     f"q {backlog} | {rate:.1f}/s | {pct:.3f}% eta {eta:.1f}d | "
                     f"{int(el)}s] {le[:45]}\033[K")
    sys.stdout.flush()


def ticker():
    n = 0
    while not STOP.is_set():
        status()
        n += 1
        if n % 10 == 0:
            save_cursor()
        STOP.wait(2)


def fail(msg):
    global ERR_SHOWN
    with LOCK:
        C["err"] += 1; C["lasterr"] = msg
        show = ERR_SHOWN < 5
        if show:
            ERR_SHOWN += 1
    if show:
        sys.stdout.write(f"\r\033[K[ERR] {msg}\n")


def check(m):
    if DEDUPE:
        with LOCK:
            if m in SEEN:
                return
            if len(SEEN) > SEEN_MAX:
                SEEN.clear()
            SEEN.add(m)
    try:
        btc_addr = derive(m, Bip44Coins.BITCOIN)
        evm_addr = derive(m, Bip44Coins.ETHEREUM)
    except Exception as e:
        fail(f"derive {e!r}")
        if DEBUG:
            traceback.print_exc()
        return

    fut = {"BTC": LP.submit(btc, btc_addr),
           "ETH": LP.submit(chain_bal, "ETH", evm_addr),
           "BNB": LP.submit(chain_bal, "BNB", evm_addr)}
    bal = {k: f.result() for k, f in fut.items()}

    missing = [k for k, v in bal.items() if v is None]
    if len(missing) == 3:
        fail("all endpoints dead")
        return
    bal = {k: (v or 0.0) for k, v in bal.items()}
    if missing:
        fail(f"dead {','.join(missing)}")

    usd = sum(bal[k] * P[k] for k in bal)
    line = (f"{m} | BTC {bal['BTC']:.8f} ETH {bal['ETH']:.8f} "
            f"BNB {bal['BNB']:.6f} | ${usd:.2f}")
    with LOCK:
        C["tried"] += 1
        ALL.write(line + "\n"); ALL.flush()
        if usd <= 0:
            return
        C["hits"] += 1
    tag = "!!! >=$25 !!!" if usd >= THRESH else "dust"
    if usd >= THRESH:
        with LOCK:
            C["big"] += 1
    sys.stdout.write(f"\r\033[K{tag} {line}\n")
    with LOCK:
        HITS.write(f"{tag} {line}\n"); HITS.flush()
    tg(f"{tag}\n{m}\nBTC {btc_addr}\nEVM {evm_addr}\nUSD ~${usd:.2f}\n"
       f"{time.strftime('%Y-%m-%d %H:%M:%S')}", 6)


def gen(mode):
    if mode == "milk":
        with LOCK:
            t = _cursor["t"]; _cursor["t"] += 1
            if _cursor["t"] > MILK_END:
                _cursor["t"] = MILK_START
        return MN.to_mnemonic(milk(t))
    if mode == "random":
        return MN.generate(128)
    vocab = (WORDS if mode == "repeat" else
             ["zoo", "all", "test", "useless", "word", "beef", "yellow",
              "abandon", "letter", "legal", "ozone", "candy", "myth"])
    w = random.choice(vocab)
    for end in WORDS:
        p = " ".join([w] * 11 + [end])
        if MN.check(p):
            return p
    return MN.generate(128)


def selftest():
    print("1/3 derivation ...", end=" ")
    m = "abandon " * 11 + "about"
    got_btc = derive(m, Bip44Coins.BITCOIN)
    got_eth = derive(m, Bip44Coins.ETHEREUM)
    exp_btc = "1LqBGSKuX5yYUonjxT5qGfpUsXKYYWeabA"
    exp_eth = "0x9858effd232b4033e47d90003d41ec34ecaeda94"
    assert got_btc == exp_btc, f"BTC mismatch {got_btc}"
    assert got_eth.lower() == exp_eth, f"ETH mismatch {got_eth}"
    print("OK")
    print("2/3 funded-address probe ...", end=" ")
    b = btc("34xp4vRoCGJym3xR7yCVPFHoCNxv4Twseo")
    assert b and b > 1000, f"BTC api {b}"
    print(f"OK {b:.2f}")
    print("3/3 evm rpcs ...")
    for c in RPC:
        live = 0
        for base in RPC[c]:
            v = rpc(base, exp_eth)
            print(f"    {c} {base} {'ok' if v is not None else 'DEAD'}")
            if v is not None:
                live += 1
        if not live:
            sys.exit(f"FAIL no live {c}")
    print("telegram:", "ok" if (TG_TOKEN and TG_CHAT) else "not configured")


def bye(sig=None, frm=None):
    STOP.set()
    save_cursor()
    el = time.time() - T0
    print(f"\r\033[K\n--- {C['tried']} tried {int(el)}s | {C['hits']} hits "
          f"| >${THRESH:.0f}: {C['big']} | err {C['err']} | cursor {_cursor['t']} ---")
    tg(f"stopped cursor {_cursor['t']} after {C['tried']} tries, {C['hits']} hits")
    sys.stdout.flush()
    os._exit(0)


def main():
    global DEDUPE, DEBUG, ALL
    ap = argparse.ArgumentParser()
    ap.add_argument("-m", "--mode", default="milk",
                    choices=["milk", "list", "repeat", "words", "random", "all"])
    ap.add_argument("-l", "--list")
    ap.add_argument("-w", "--workers", type=int, default=4)
    ap.add_argument("-d", "--delay", type=float, default=0.05)
    ap.add_argument("--max", type=int, default=0)
    ap.add_argument("--no-all", action="store_true")
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--fresh", action="store_true", help="ignore saved cursor")
    a = ap.parse_args()

    DEBUG = a.debug
    signal.signal(signal.SIGINT, bye)
    signal.signal(signal.SIGTERM, bye)

    if a.selftest:
        selftest(); print("all green"); return

    prices()
    for c in RPC:
        if not pick(c):
            sys.exit(f"dead chain {c}, cannot start")
    print("endpoints ok")

    DEDUPE = a.mode != "milk"
    if a.no_all:
        ALL = open(os.devnull, "w")
    if not a.fresh:
        load_cursor()

    if a.mode == "list":
        if not a.list:
            sys.exit("-m list needs -l FILE")
        q = [l.strip() for l in open(a.list)
             if l.strip() and not l.startswith("#")]
        with ThreadPoolExecutor(max_workers=a.workers) as ex:
            list(ex.map(check, q))
        bye(); return

    print(f"hunting from {_cursor['t']}  (Ctrl-C to stop)")
    tg(f"started from {_cursor['t']}")
    threading.Thread(target=ticker, daemon=True).start()
    modes = ["milk", "repeat", "words", "random"] if a.mode == "all" else [a.mode]
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        while True:
            with LOCK:
                backlog = SUB["n"] - C["tried"]
            if backlog >= a.workers * 3:
                time.sleep(a.delay)
                continue
            with LOCK:
                SUB["n"] += 1
            ex.submit(check, gen(random.choice(modes)))
            with LOCK:
                n = C["tried"]
            if a.max and n >= a.max:
                break
            time.sleep(a.delay)
    bye()


if __name__ == "__main__":
    main()
