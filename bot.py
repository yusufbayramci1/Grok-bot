import os
import time
import json
import base64
import threading
import requests
from datetime import datetime
from flask import Flask, jsonify, request
from flask_cors import CORS

# Opsiyonel: Gerçek cüzdan (Live Mode) için solana/solders kütüphaneleri
# pip install flask flask-cors requests solders solana
try:
    from solders.keypair import Keypair
    from solders.transaction import VersionedTransaction
    from solana.rpc.api import Client as SolanaClient
    SOLANA_LIB_AVAILABLE = True
except ImportError:
    SOLANA_LIB_AVAILABLE = False

app = Flask(__name__)
CORS(app)

STATE_FILE = "swarm_state.json"

# --- VARSAYILAN AYARLAR ---
DEFAULT_CONFIG = {
    "mode": "PAPER",               # "PAPER" veya "LIVE"
    "is_running": True,
    "initial_balance": 280.0,
    "cash": 280.0,
    "pos_size_pct": 8.0,           # İşlem başı max bakiye %8
    "stop_loss_pct": 6.0,          # Zarar kes %6
    "trail_pct": 12.0,             # Trailing stop tetikleme %12
    "min_age_min": 30,             # Min 30 dk
    "max_age_hr": 72,              # Max 72 saat
    "min_mcap": 300000,            # $300K
    "max_mcap": 20000000,          # $20M
    "min_liq": 40000,              # $40K
    "max_open_positions": 5,
    "gemini_api_key": "",
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "solana_rpc_url": "https://api.mainnet-beta.solana.com",
    "private_key_base58": ""       # Sadece LIVE modda kullanılır (izole cüzdan!)
}

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {
        "config": DEFAULT_CONFIG.copy(),
        "open_positions": [],
        "closed_trades": [],
        "logs": [],
        "stats": {"scanned": 0, "killed": 0, "passed": 0, "last_batch_count": 0}
    }

state = load_state()
seen_tokens = set()

def save_state():
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)

def add_log(tag, msg):
    entry = {
        "time": datetime.now().strftime("%H:%M:%S"),
        "tag": tag,
        "msg": msg
    }
    state["logs"].insert(0, entry)
    state["logs"] = state["logs"][:150]
    print(f"[{entry['time']}] [{tag}] {msg}")

def send_telegram(text):
    token = state["config"].get("telegram_bot_token")
    chat_id = state["config"].get("telegram_chat_id")
    if not token or not chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=5
        )
    except Exception:
        pass

# --- ÇOK KAYNAKLI GENİŞ TARAMA (TÜM SOLANA HAVUZLARI) ---
def discover_all_solana_tokens():
    """DexScreener + GeckoTerminal kaynaklarını birleştirerek 150-250+ token toplar."""
    addresses = set()

    # 1. DexScreener Latest Profiles
    try:
        r = requests.get("https://api.dexscreener.com/token-profiles/latest/v1", timeout=8).json()
        for item in r:
            if item.get("chainId") == "solana":
                addresses.add(item["tokenAddress"])
    except Exception:
        pass

    # 2. DexScreener Latest & Top Boosts
    for endpoint in ["latest", "top"]:
        try:
            r = requests.get(f"https://api.dexscreener.com/token-boosts/{endpoint}/v1", timeout=8).json()
            for item in r:
                if item.get("chainId") == "solana":
                    addresses.add(item["tokenAddress"])
        except Exception:
            pass

    # 3. GeckoTerminal Yeni ve Trend Solana Havuzları (Çoklu Sayfa)
    for pool_type in ["new_pools", "trending_pools"]:
        for page in [1, 2, 3]:
            try:
                url = f"https://api.geckoterminal.com/api/v2/networks/solana/{pool_type}?page={page}"
                r = requests.get(url, headers={"Accept": "application/json"}, timeout=8).json()
                for pool in r.get("data", []):
                    rel = pool.get("relationships", {}).get("base_token", {}).get("data", {}).get("id", "")
                    if rel.startswith("solana_"):
                        addresses.add(rel.replace("solana_", ""))
            except Exception:
                pass

    return list(addresses)

def get_batch_pair_details(token_addresses):
    """DexScreener batch endpoint ile tek seferde 30 tokenın verisini hızlıca çeker."""
    results = []
    for i in range(0, len(token_addresses), 30):
        chunk = ",".join(token_addresses[i:i+30])
        try:
            r = requests.get(f"https://api.dexscreener.com/latest/dex/tokens/{chunk}", timeout=10).json()
            pairs = r.get("pairs", [])
            # Her token için en yüksek likiditeli Solana havuzunu seç
            best_by_token = {}
            for p in pairs:
                if p.get("chainId") != "solana":
                    continue
                addr = p.get("baseToken", {}).get("address")
                liq = float(p.get("liquidity", {}).get("usd", 0))
                if addr not in best_by_token or liq > float(best_by_token[addr].get("liquidity", {}).get("usd", 0)):
                    best_by_token[addr] = p
            results.extend(best_by_token.values())
        except Exception:
            pass
    return results

def check_rugcheck(address):
    try:
        r = requests.get(f"https://api.rugcheck.xyz/v1/tokens/{address}/report/summary", timeout=8)
        if r.status_code != 200:
            return False, "RugCheck verisi yok"
        risks = r.json().get("risks", [])
        for risk in risks:
            name = risk.get("name", "").lower()
            if "mint" in name and ("mutable" in name or "not revoked" in name):
                return False, "Mint iptal edilmemiş"
            if "lp" in name and ("unlocked" in name or "low liquidity" in name):
                return False, "LP yakılmamış/kilitli değil"
        return True, "OK"
    except Exception:
        return False, "RugCheck zaman aşımı"

def evaluate_bear_analyst(symbol, mcap, liq, buys, sells):
    api_key = state["config"].get("gemini_api_key")
    if api_key:
        try:
            prompt = (
                f"Sen Bear (Şüpheci) ve Analyst ajanlarısın. Token: ${symbol}, MCap:${mcap:.0f}, "
                f"Liq: ${liq:.0f}, 24s Alım: {buys}, Satım: {sells}. "
                f"Sadece JSON döndür: {{\"bear\": \"1 kısa risk cümlesi\", \"score\": 0.80}}"
            )
            res = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}",
                json={"contents": [{"parts": [{"text": prompt}]}]},
                timeout=10
            ).json()
            txt = res["candidates"][0]["content"]["parts"][0]["text"]
            start, end = txt.find("{"), txt.rfind("}") + 1
            if start != -1 and end != -1:
                return json.loads(txt[start:end])
        except Exception:
            pass

    buy_ratio = buys / max(1, sells)
    score = min(0.95, max(0.35, (buy_ratio * 0.45) + (0.30 if liq > 80000 else 0.15)))
    bear_note = f"Alım/Satım oranı {buy_ratio:.2f}x; ani volatilite riski izlenmeli"
    return {"bear": bear_note, "score": round(score, 2)}

# --- JUPITER SWAP (GERÇEK CÜZDAN İŞLEMİ - LIVE MODE) ---
SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"

def execute_jupiter_swap(input_mint, output_mint, amount_raw):
    """Gerçek cüzdan ile Jupiter Aggregator üzerinden takas yapar."""
    if not SOLANA_LIB_AVAILABLE:
        raise RuntimeError("solana ve solders kütüphaneleri yüklü değil!")
    pk = state["config"].get("private_key_base58")
    if not pk:
        raise RuntimeError("LIVE mod için Private Key girilmemiş!")

    keypair = Keypair.from_base58_string(pk)
    client = SolanaClient(state["config"]["solana_rpc_url"])

    quote = requests.get(
        "https://quote-api.jup.ag/v6/quote",
        params={"inputMint": input_mint, "outputMint": output_mint, "amount": int(amount_raw), "slippageBps": 250},
        timeout=10
    ).json()

    swap_res = requests.post(
        "https://quote-api.jup.ag/v6/swap",
        json={"quoteResponse": quote, "userPublicKey": str(keypair.pubkey()), "wrapAndUnwrapSol": True},
        timeout=10
    ).json()

    raw_tx = VersionedTransaction.from_bytes(base64.b64decode(swap_res["swapTransaction"]))
    signed_tx = VersionedTransaction(raw_tx.message, [keypair])
    tx_sig = client.send_raw_transaction(bytes(signed_tx))
    return str(tx_sig.value)

# --- POZİSYON YÖNETİMİ & RİSK MOTORU ---
def update_open_positions():
    if not state["open_positions"]:
        return
    cfg = state["config"]
    sl_pct = cfg["stop_loss_pct"] / 100.0
    trail_pct = cfg["trail_pct"] / 100.0

    addrs = [p["address"] for p in state["open_positions"]]
    pairs = {p["baseToken"]["address"]: p for p in get_batch_pair_details(addrs)}

    for i in range(len(state["open_positions"]) - 1, -1, -1):
        pos = state["open_positions"][i]
        pair = pairs.get(pos["address"])
        if not pair:
            continue

        cur_price = float(pair.get("priceUsd", pos["current_price"]))
        pos["current_price"] = cur_price
        if cur_price > pos["peak_price"]:
            pos["peak_price"] = cur_price

        pnl_pct = (cur_price - pos["entry_price"]) / pos["entry_price"]
        peak_gain = (pos["peak_price"] - pos["entry_price"]) / pos["entry_price"]
        drop_from_peak = (pos["peak_price"] - cur_price) / pos["peak_price"]

        if pnl_pct <= -sl_pct:
            close_position(i, cur_price, f"Stop-Loss (-{cfg['stop_loss_pct']:.0f}%)")
        elif peak_gain >= trail_pct and drop_from_peak >= 0.05:
            close_position(i, cur_price, f"Trailing Stop (+{pnl_pct*100:.1f}%)")

def close_position(index, exit_price, reason):
    pos = state["open_positions"].pop(index)
    pnl_pct = (exit_price - pos["entry_price"]) / pos["entry_price"]
    exit_val = pos["invested_usd"] * (1 + pnl_pct)
    net_pnl = exit_val - pos["invested_usd"]

    if state["config"]["mode"] == "LIVE":
        try:
            # LIVE modda token bakiyesini USDC'ye geri sat
            tx = execute_jupiter_swap(pos["address"], USDC_MINT, pos.get("raw_token_amount", 0))
            add_log("EXECUTOR", f"LIVE SATIŞ TX: {tx}")
        except Exception as e:
            add_log("KILL", f"LIVE Satış Hatası (${pos['symbol']}): {e}")

    state["config"]["cash"] += exit_val
    now = datetime.now()
    state["closed_trades"].insert(0, {
        "date": now.strftime("%d.%m.%Y"),
        "time": now.strftime("%H:%M"),
        "symbol": pos["symbol"],
        "address": pos["address"],
        "entry_price": pos["entry_price"],
        "exit_price": exit_price,
        "invested_usd": pos["invested_usd"],
        "net_pnl_usd": net_pnl,
        "pnl_pct": pnl_pct * 100,
        "reason": reason
    })
    msg = f"SATILDI ${pos['symbol']} \vert{} Net: {'+' if net_pnl>=0 else ''}${net_pnl:.2f} ({pnl_pct*100:.1f}%) • {reason}"
    add_log("EXECUTOR", msg)
    send_telegram(f"🔔 <b>SWARM DESK</b>\n{msg}")
    save_state()

# --- 7/24 ARKA PLAN TARAMA DÖNGÜSÜ ---
def scanner_worker():
    while True:
        if state["config"]["is_running"]:
            try:
                update_open_positions()
                cfg = state["config"]
                all_addrs = discover_all_solana_tokens()
                state["stats"]["last_batch_count"] = len(all_addrs)
                new_addrs = [a for a in all_addrs if a not in seen_tokens]
                add_log("SCOUT", f"Toplam {len(all_addrs)} havuz bulundu, {len(new_addrs)} yeni token inceleniyor...")

                pairs = get_batch_pair_details(new_addrs)
                for pair in pairs:
                    addr = pair["baseToken"]["address"]
                    seen_tokens.add(addr)
                    state["stats"]["scanned"] += 1

                    symbol = pair["baseToken"].get("symbol", "UNKNOWN")
                    mcap = float(pair.get("marketCap") or pair.get("fdv") or 0)
                    liq = float(pair.get("liquidity", {}).get("usd", 0))
                    price = float(pair.get("priceUsd", 0))
                    created = pair.get("pairCreatedAt", 0)
                    age_min = (time.time() * 1000 - created) / 60000 if created else 60

                    if (age_min < cfg["min_age_min"] or age_min > cfg["max_age_hr"] * 60 or
                        mcap < cfg["min_mcap"] or mcap > cfg["max_mcap"] or
                        liq < cfg["min_liq"] or price <= 0):
                        state["stats"]["killed"] += 1
                        continue

                    ok, reason = check_rugcheck(addr)
                    if not ok:
                        state["stats"]["killed"] += 1
                        add_log("KILL", f"${symbol} elendi: {reason}")
                        continue

                    buys = pair.get("txns", {}).get("h24", {}).get("buys", 10)
                    sells = pair.get("txns", {}).get("h24", {}).get("sells", 10)
                    verdict = evaluate_bear_analyst(symbol, mcap, liq, buys, sells)
                    add_log("DEBATE", f"${symbol} | Bear: {verdict['bear']} → Skor: {verdict['score']}")

                    if verdict["score"] < 0.70:
                        state["stats"]["killed"] += 1
                        continue

                    if len(state["open_positions"]) < cfg["max_open_positions"] and cfg["cash"] >= 10:
                        invest = cfg["cash"] * (cfg["pos_size_pct"] / 100.0)
                        if cfg["mode"] == "LIVE":
                            try:
                                # USDC (6 decimal) cinsinden alım
                                tx = execute_jupiter_swap(USDC_MINT, addr, int(invest * 1_000_000))
                                add_log("EXECUTOR", f"LIVE ALIM TX: {tx}")
                            except Exception as e:
                                add_log("KILL", f"LIVE Alım Başarısız (${symbol}): {e}")
                                continue

                        cfg["cash"] -= invest
                        state["stats"]["passed"] += 1
                        state["open_positions"].append({
                            "symbol": symbol,
                            "address": addr,
                            "entry_price": price,
                            "current_price": price,
                            "peak_price": price,
                            "invested_usd": invest,
                            "opened_at": datetime.now().strftime("%H:%M")
                        })
                        msg = f"ALINDI ${symbol} (${invest:.2f} @${price:.6f}) | Mod: {cfg['mode']}"
                        add_log("EXECUTOR", msg)
                        send_telegram(f"🚀 <b>SWARM DESK</b>\n{msg}")

                save_state()
            except Exception as e:
                add_log("KILL", f"Döngü hatası: {e}")
        time.sleep(30)

# --- WEB ARAYÜZÜ İÇİN REST API UÇ NOKTALARI ---
@app.route("/api/state", methods=["GET"])
def api_get_state():
    safe_state = json.loads(json.dumps(state))
    # Güvenlik için private key'i web arayüzüne geri gönderme
    safe_state["config"]["private_key_base58"] = "***GİZLİ***" if state["config"].get("private_key_base58") else ""
    return jsonify(safe_state)

@app.route("/api/config", methods=["POST"])
def api_update_config():
    data = request.json or {}
    for k, v in data.items():
        if k == "private_key_base58" and (not v or v == "***GİZLİ***"):
            continue
        if k in state["config"]:
            state["config"][k] = v
    save_state()
    return jsonify({"status": "ok"})

@app.route("/api/close/<int:idx>", methods=["POST"])
def api_manual_close(idx):
    if 0 <= idx < len(state["open_positions"]):
        pos = state["open_positions"][idx]
        close_position(idx, pos["current_price"], "Manuel Satış")
    return jsonify({"status": "ok"})

@app.route("/api/reset", methods=["POST"])
def api_reset():
    cfg = state["config"]
    cfg["cash"] = cfg["initial_balance"]
    state["open_positions"] = []
    state["closed_trades"] = []
    state["stats"] = {"scanned": 0, "killed": 0, "passed": 0, "last_batch_count": 0}
    seen_tokens.clear()
    save_state()
    return jsonify({"status": "ok"})

if __name__ == "__main__":
    t = threading.Thread(target=scanner_worker, daemon=True)
    t.start()
    print("SWARM DESK 7/24 Motoru Çalışıyor -> http://0.0.0.0:8000")
    app.run(host="0.0.0.0", port=8000)
