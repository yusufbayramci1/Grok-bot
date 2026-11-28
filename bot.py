import os
import time
import json
import threading
import requests
from datetime import datetime
from flask import Flask, jsonify, request, Response
from flask_cors import CORS

app = Flask(__name__)
CORS(app, resources={r"/*": {"origins": "*"}})

STATE_FILE = "swarm_state.json"

DEFAULT_CONFIG = {
    "mode": "PAPER",
    "is_running": True,
    "initial_balance": 280.0,
    "cash": 280.0,
    "pos_size_pct": 8.0,
    "stop_loss_pct": 8.0,
    "trail_pct": 15.0,
    "min_age_min": 15,
    "max_age_hr": 96,
    "min_mcap": 150000,
    "max_mcap": 25000000,
    "min_liq": 25000,
    "max_open_positions": 5,
    "gemini_api_key": "",
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "solana_rpc_url": "https://api.mainnet-beta.solana.com",
    "private_key_base58": ""
}

def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                for k, v in DEFAULT_CONFIG.items():
                    data.setdefault("config", {}).setdefault(k, v)
                data.setdefault("debates", [])
                data.setdefault("equity_history", [{"time": datetime.now().strftime("%H:%M"), "equity": 280.0}])
                return data
        except Exception:
            pass
    return {
        "config": DEFAULT_CONFIG.copy(),
        "open_positions": [],
        "closed_trades": [],
        "debates": [],
        "equity_history": [{"time": datetime.now().strftime("%H:%M"), "equity": 280.0}],
        "logs": [],
        "stats": {"scanned": 0, "killed": 0, "passed": 0, "last_batch_count": 0}
    }

state = load_state()
seen_tokens = {}
worker_started = False

def record_equity_point():
    open_val = 0.0
    for p in state["open_positions"]:
        pnl_pct = (p["current_price"] - p["entry_price"]) / p["entry_price"]
        open_val += p["invested_usd"] * (1 + pnl_pct)
    total_eq = round(state["config"]["cash"] + open_val, 2)
    now_str = datetime.now().strftime("%H:%M")
    hist = state.setdefault("equity_history", [])
    if not hist or hist[-1]["equity"] != total_eq or hist[-1]["time"] != now_str:
        hist.append({"time": now_str, "equity": total_eq})
        state["equity_history"] = hist[-80:]

def save_state():
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"State kayıt hatası: {e}")

def add_log(tag, msg):
    entry = {"time": datetime.now().strftime("%H:%M:%S"), "tag": tag, "msg": msg}
    state["logs"].insert(0, entry)
    state["logs"] = state["logs"][:200]
    print(f"[{entry['time']}] [{tag}] {msg}", flush=True)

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

def call_llm_agent(system_role, user_prompt, api_key):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    payload = {
        "systemInstruction": {"parts": [{"text": system_role}]},
        "contents": [{"parts": [{"text": user_prompt}]}],
        "generationConfig": {"temperature": 0.4, "maxOutputTokens": 450}
    }
    res = requests.post(url, json=payload, timeout=15)
    res.raise_for_status()
    return res.json()["candidates"][0]["content"]["parts"][0]["text"].strip()

def run_4_agent_council(token_data):
    api_key = state["config"].get("gemini_api_key", "").strip()
    symbol = token_data["symbol"]
    market_brief = (
        f"Token: ${symbol} | MCap: ${token_data['mcap']:,.0f} \vert{} Likidite:${token_data['liq']:,.0f} | "
        f"24s Hacim: ${token_data['vol_24h']:,.0f} | 24s Alım/Satım: {token_data['buys']}/{token_data['sells']} | "
        f"5dk Değişim: %{token_data['change_5m']} | 1s Değişim: %{token_data['change_1h']} | Yaş: {token_data['age_min']:.0f} dk"
    )

    if not api_key:
        buy_ratio = token_data["buys"] / max(1, token_data["sells"])
        score = min(0.92, max(0.35, (buy_ratio * 0.45) + (0.25 if token_data["liq"] > 50000 else 0.1)))
        decision = "EXECUTE" if score >= 0.72 else "VETO"
        record = {
            "time": datetime.now().strftime("%H:%M:%S"),
            "symbol": symbol,
            "decision": decision,
            "bear": "⚠️ Gemini API Key girilmediği için AI ajanları uyku modunda (kantitatif mod aktif).",
            "analyst": f"Alım/Satım oranı: {buy_ratio:.2f}x, Hacim: ${token_data['vol_24h']:,.0f}",
            "risk": f"Sabit %{state['config']['pos_size_pct']} pozisyon, -%{state['config']['stop_loss_pct']} SL",
            "chief": f"Kantitatif Skor: {score:.2f} -> {decision}"
        }
        state["debates"].insert(0, record)
        state["debates"] = state["debates"][:40]
        return decision == "EXECUTE", state["config"]["pos_size_pct"], state["config"]["stop_loss_pct"]

    try:
        bear_report = call_llm_agent(
            "Sen kripto fonundaki BEAR (Şüpheci) ajanısın. Tek görevin bu işlemi engellemek. "
            "Token verilerine bakarak bu coinin neden bir tuzak, tepe noktası veya kötü bir işlem olduğuna dair tam 3 kısa madde yaz. Türkçe yanıt ver.",
            market_brief, api_key
        )
        add_log("BEAR", f"${symbol} için 3 risk maddesi sundu.")

        analyst_report = call_llm_agent(
            "Sen kripto fonundaki ANALYST ajanısın. Bear ajanının öne sürdüğü 3 itirazı oku ve piyasa verilerini kullanarak "
            "bu itirazların geçerli olup olmadığını değerlendir. Kısa ve net bir karşı analiz yaz. Türkçe yanıt ver.",
            f"PİYASA VERİSİ:\n{market_brief}\n\nBEAR RAPORU:\n{bear_report}", api_key
        )
        add_log("ANALYST", f"${symbol} için Bear itirazlarını yanıtladı.")

        risk_report = call_llm_agent(
            f"Sen RISK MANAGER ajanısın. Mevcut boşta nakit: ${state['config']['cash']:.2f}, Açık pozisyon sayısı: {len(state['open_positions'])}/{state['config']['max_open_positions']}. "
            f"Max izin verilen pozisyon payı: %{state['config']['pos_size_pct']}. "
            "Bu işlemin volatilitesine göre önerilen pozisyon yüzdesini ve Stop-Loss yüzdesini tek paragrafta belirt. Türkçe yanıt ver.",
            f"PİYASA VERİSİ:\n{market_brief}\n\nBEAR:\n{bear_report}\n\nANALYST:\n{analyst_report}", api_key
        )
        add_log("RISK", f"${symbol} için sermaye ve stop-loss sınırlarını hesapladı.")

        chief_raw = call_llm_agent(
            "Sen CHIEF OF STAFF (Yönetici Ajan) olarak son kararı veriyorsun. Bear, Analyst ve Risk raporlarını incele. "
            "Sadece aşağıdaki geçerli JSON formatında yanıt ver:\n"
            '{"decision": "EXECUTE veya VETO", "recommended_size_pct": 6.0, "recommended_sl_pct": 8.0, "summary": "Kararın 1 cümlelik Türkçe gerekçesi"}',
            f"VERİ:\n{market_brief}\n\nBEAR:\n{bear_report}\n\nANALYST:\n{analyst_report}\n\nRISK:\n{risk_report}", api_key
        )

        start, end = chief_raw.find("{"), chief_raw.rfind("}") + 1
        chief_json = json.loads(chief_raw[start:end])

        decision = str(chief_json.get("decision", "VETO")).upper()
        rec_size = min(float(state["config"]["pos_size_pct"]), max(2.0, float(chief_json.get("recommended_size_pct", 5.0))))
        rec_sl = min(20.0, max(4.0, float(chief_json.get("recommended_sl_pct", state["config"]["stop_loss_pct"]))))
        summary = chief_json.get("summary", "Karar verildi.")

        record = {
            "time": datetime.now().strftime("%H:%M:%S"),
            "symbol": symbol,
            "decision": decision,
            "bear": bear_report,
            "analyst": analyst_report,
            "risk": risk_report,
            "chief": summary
        }
        state["debates"].insert(0, record)
        state["debates"] = state["debates"][:40]
        save_state()

        add_log("CHIEF", f"${symbol} NİHAİ KARAR: <b>{decision}</b> — {summary}")
        return decision == "EXECUTE", rec_size, rec_sl

    except Exception as e:
        add_log("KILL", f"AI Konsey Hatası (${symbol}): {str(e)[:80]}")
        return False, state["config"]["pos_size_pct"], state["config"]["stop_loss_pct"]

def discover_all_solana_tokens():
    addresses = set()
    headers = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}

    for ep, pages in [("pools", [1, 2, 3, 4]), ("trending_pools", [1, 2, 3]), ("new_pools", [1, 2, 3])]:
        for page in pages:
            try:
                url = f"https://api.geckoterminal.com/api/v2/networks/solana/{ep}?page={page}"
                res = requests.get(url, headers=headers, timeout=8)
                if res.status_code == 200:
                    for pool in res.json().get("data", []):
                        rel = pool.get("relationships", {}).get("base_token", {}).get("data", {}).get("id", "")
                        if rel.startswith("solana_"):
                            addresses.add(rel.replace("solana_", ""))
                time.sleep(0.12)
            except Exception:
                pass

    for q in ["SOL", "RAY", "PUMP", "AI", "CAT", "DOG", "PEPE", "MEME"]:
        try:
            res = requests.get(f"https://api.dexscreener.com/latest/dex/search?q={q}", headers=headers, timeout=8)
            if res.status_code == 200:
                for p in res.json().get("pairs", []):
                    if p.get("chainId") == "solana":
                        addr = p.get("baseToken", {}).get("address")
                        if addr:
                            addresses.add(addr)
        except Exception:
            pass

    ignore = {
        "So11111111111111111111111111111111111111112",
        "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
        "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
    }
    return [a for a in addresses if a not in ignore]

def get_batch_pair_details(token_addresses):
    results = []
    for i in range(0, len(token_addresses), 30):
        chunk = ",".join(token_addresses[i:i+30])
        try:
            r = requests.get(f"https://api.dexscreener.com/latest/dex/tokens/{chunk}", timeout=10)
            if r.status_code != 200:
                continue
            pairs = r.json().get("pairs") or []
            best_by_token = {}
            for p in pairs:
                if p.get("chainId") != "solana":
                    continue
                addr = p.get("baseToken", {}).get("address")
                liq = float(p.get("liquidity", {}).get("usd", 0))
                if addr not in best_by_token or liq > float(best_by_token[addr].get("liquidity", {}).get("usd", 0)):
                    best_by_token[addr] = p
            results.extend(best_by_token.values())
            time.sleep(0.15)
        except Exception:
            pass
    return results

def check_rugcheck(address):
    try:
        r = requests.get(f"https://api.rugcheck.xyz/v1/tokens/{address}/report/summary", timeout=7)
        if r.status_code != 200:
            return True, "OK"
        for risk in (r.json().get("risks") or []):
            name = risk.get("name", "").lower()
            if "mint" in name and ("mutable" in name or "not revoked" in name):
                return False, "Mint iptal edilmemiş"
            if "lp" in name and ("unlocked" in name or "low liquidity" in name):
                return False, "LP kilitli/yanmış değil"
        return True, "OK"
    except Exception:
        return True, "OK"

def update_open_positions():
    if not state["open_positions"]:
        return
    cfg = state["config"]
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

        sl_pct = pos.get("custom_sl_pct", cfg["stop_loss_pct"]) / 100.0
        pnl_pct = (cur_price - pos["entry_price"]) / pos["entry_price"]
        peak_gain = (pos["peak_price"] - pos["entry_price"]) / pos["entry_price"]
        drop_from_peak = (pos["peak_price"] - cur_price) / pos["peak_price"]

        if pnl_pct <= -sl_pct:
            close_position(i, cur_price, f"Risk Stop-Loss (-{sl_pct*100:.0f}%)")
        elif peak_gain >= trail_pct and drop_from_peak >= 0.05:
            close_position(i, cur_price, f"Trailing Stop (+{pnl_pct*100:.1f}%)")

def close_position(index, exit_price, reason):
    pos = state["open_positions"].pop(index)
    pnl_pct = (exit_price - pos["entry_price"]) / pos["entry_price"]
    exit_val = pos["invested_usd"] * (1 + pnl_pct)
    net_pnl = exit_val - pos["invested_usd"]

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
    record_equity_point()
    msg = f"SATILDI ${pos['symbol']} \vert{} Net: {'+' if net_pnl>=0 else ''}${net_pnl:.2f} ({pnl_pct*100:.1f}%) • {reason}"
    add_log("EXECUTOR", msg)
    send_telegram(f"🔔 <b>SWARM DESK</b>\n{msg}")
    save_state()

def scanner_worker():
    add_log("SCOUT", "6 Ajanlı Multi-Agent Sistem başlatıldı!")
    while True:
        if state["config"]["is_running"]:
            try:
                update_open_positions()
                record_equity_point()
                cfg = state["config"]
                now_ts = time.time()

                expired = [k for k, v in seen_tokens.items() if now_ts - v > 3600]
                for k in expired:
                    del seen_tokens[k]

                all_addrs = discover_all_solana_tokens()
                state["stats"]["last_batch_count"] = len(all_addrs)
                new_addrs = [a for a in all_addrs if a not in seen_tokens]
                add_log("SCOUT", f"{len(all_addrs)} havuz tarandı, {len(new_addrs)} yeni aday filtreleniyor...")

                pairs = get_batch_pair_details(new_addrs)
                for pair in pairs:
                    addr = pair["baseToken"]["address"]
                    seen_tokens[addr] = now_ts
                    state["stats"]["scanned"] += 1

                    symbol = pair["baseToken"].get("symbol", "UNKNOWN")
                    mcap = float(pair.get("marketCap") or pair.get("fdv") or 0)
                    liq = float(pair.get("liquidity", {}).get("usd", 0))
                    price = float(pair.get("priceUsd", 0))
                    vol_24h = float(pair.get("volume", {}).get("h24", 0))
                    created = pair.get("pairCreatedAt", 0)
                    age_min = (now_ts * 1000 - created) / 60000 if created else 120

                    if (age_min < cfg["min_age_min"] or age_min > cfg["max_age_hr"] * 60 or
                        mcap < cfg["min_mcap"] or mcap > cfg["max_mcap"] or
                        liq < cfg["min_liq"] or price <= 0):
                        state["stats"]["killed"] += 1
                        continue

                    ok, reason = check_rugcheck(addr)
                    if not ok:
                        state["stats"]["killed"] += 1
                        add_log("FILTER", f"${symbol} elendi: {reason}")
                        continue

                    token_data = {
                        "symbol": symbol, "mcap": mcap, "liq": liq, "vol_24h": vol_24h,
                        "buys": pair.get("txns", {}).get("h24", {}).get("buys", 10),
                        "sells": pair.get("txns", {}).get("h24", {}).get("sells", 10),
                        "change_5m": pair.get("priceChange", {}).get("m5", 0),
                        "change_1h": pair.get("priceChange", {}).get("h1", 0),
                        "age_min": age_min
                    }

                    approved, rec_size_pct, rec_sl_pct = run_4_agent_council(token_data)
                    if not approved:
                        state["stats"]["killed"] += 1
                        continue

                    already_open = any(p["address"] == addr for p in state["open_positions"])
                    if not already_open and len(state["open_positions"]) < cfg["max_open_positions"] and cfg["cash"] >= 10:
                        invest = cfg["cash"] * (rec_size_pct / 100.0)
                        cfg["cash"] -= invest
                        state["stats"]["passed"] += 1
                        state["open_positions"].append({
                            "symbol": symbol,
                            "address": addr,
                            "entry_price": price,
                            "current_price": price,
                            "peak_price": price,
                            "invested_usd": invest,
                            "custom_sl_pct": rec_sl_pct,
                            "opened_at": datetime.now().strftime("%H:%M")
                        })
                        record_equity_point()
                        msg = f"ALINDI ${symbol} (${invest:.2f} [\%{rec_size_pct}] @${price:.6f} | SL: -%{rec_sl_pct})"
                        add_log("EXECUTOR", msg)
                        send_telegram(f"🚀 <b>SWARM DESK (AI ONAYLI)</b>\n{msg}")

                    time.sleep(2)

                save_state()
            except Exception as e:
                add_log("KILL", f"Döngü hatası: {e}")
        time.sleep(25)

@app.route("/api/state", methods=["GET"])
def api_get_state():
    safe_state = json.loads(json.dumps(state))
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
    state["debates"] = []
    state["equity_history"] = [{"time": datetime.now().strftime("%H:%M"), "equity": cfg["initial_balance"]}]
    state["stats"] = {"scanned": 0, "killed": 0, "passed": 0, "last_batch_count": 0}
    seen_tokens.clear()
    save_state()
    return jsonify({"status": "ok"})

@app.route("/", methods=["GET"])
def serve_dashboard():
    if os.path.exists("index.html"):
        with open("index.html", "r", encoding="utf-8") as f:
            return Response(f.read(), mimetype="text/html")
    return "SWARM DESK 6-Agent API Aktif!"

if __name__ == "__main__":
    if not worker_started:
        worker_started = True
        t = threading.Thread(target=scanner_worker, daemon=True)
        t.start()
    print("SWARM DESK 6-Agent + Grafik Sistem Çalışıyor -> http://localhost:8000")
    app.run(host="0.0.0.0", port=8000, debug=False, use_reloader=False)
