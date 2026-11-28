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
                return data
        except Exception:
            pass
    return {
        "config": DEFAULT_CONFIG.copy(),
        "open_positions": [],
        "closed_trades": [],
        "debates": [],
        "logs": [],
        "stats": {"scanned": 0, "killed": 0, "passed": 0, "last_batch_count": 0}
    }

state = load_state()
seen_tokens = {}
worker_started = False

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

# --- YAPAY ZEKA AJAN ÇAĞRI MOTORU (GEMINI MULTI-AGENT) ---
def call_llm_agent(system_role, user_prompt, api_key):
    """Her ajan için ayrı rol ve sistem talimatı ile Gemini modelini çağırır."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    payload = {
        "systemInstruction": {"parts": [{"text": system_role}]},
        "contents": [{"parts": [{"text": user_prompt}]}],
        "generationConfig": {"temperature": 0.4, "maxOutputTokens": 450}
    }
    res = requests.post(url, json=payload, timeout=15)
    res.raise_for_status()
    data = res.json()
    return data["candidates"][0]["content"]["parts"][0]["text"].strip()

def run_4_agent_council(token_data):
    """
    Ajan 3 (Bear) -> Ajan 4 (Analyst) -> Ajan 5 (Risk) -> Ajan 6 (Chief of Staff)
    Gerçek çoklu ajan tartışma zinciri.
    """
    api_key = state["config"].get("gemini_api_key", "").strip()
    symbol = token_data["symbol"]
    market_brief = (
        f"Token: ${symbol} | MCap: ${token_data['mcap']:,.0f} \vert{} Likidite:${token_data['liq']:,.0f} | "
        f"24s Hacim: ${token_data['vol_24h']:,.0f} | 24s Alım/Satım: {token_data['buys']}/{token_data['sells']} | "
        f"5dk Değişim: %{token_data['change_5m']} | 1s Değişim: %{token_data['change_1h']} | Yaş: {token_data['age_min']:.0f} dk"
    )

    # Eğer Gemini API Key girilmemişse kullanıcıyı uyar ve temel kantitatif yedek motoru çalıştır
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
        # 1. AJAN: BEAR (ŞÜPHECİ / ŞEYTANIN AVUKATI)
        bear_report = call_llm_agent(
            "Sen kripto fonundaki BEAR (Şüpheci) ajanısın. Tek görevin bu işlemi engellemek. "
            "Token verilerine bakarak bu coinin neden bir tuzak, tepe noktası veya kötü bir işlem olduğuna dair tam 3 kısa madde yaz. Türkçe yanıt ver.",
            market_brief,
            api_key
        )
        add_log("BEAR", f"${symbol} için 3 risk maddesi sundu.")

        # 2. AJAN: ANALYST (MOMENTUM & VERİ ANALİSTİ)
        analyst_report = call_llm_agent(
            "Sen kripto fonundaki ANALYST ajanısın. Bear ajanının öne sürdüğü 3 itirazı oku ve piyasa verilerini kullanarak "
            "bu itirazların geçerli olup olmadığını değerlendir. Kısa ve net bir karşı analiz yaz. Türkçe yanıt ver.",
            f"PİYASA VERİSİ:\n{market_brief}\n\nBEAR RAPORU:\n{bear_report}",
            api_key
        )
        add_log("ANALYST", f"${symbol} için Bear itirazlarını yanıtladı.")

        # 3. AJAN: RISK MANAGER (RİSK VE SERMAYE YÖNETİCİSİ)
        risk_report = call_llm_agent(
            f"Sen RISK MANAGER ajanısın. Mevcut boşta nakit: ${state['config']['cash']:.2f}, Açık pozisyon sayısı: {len(state['open_positions'])}/{state['config']['max_open_positions']}. "
            f"Max izin verilen pozisyon payı: %{state['config']['pos_size_pct']}. "
            "Bu işlemin volatilitesine göre önerilen pozisyon yüzdesini (örneğin %4 veya %8) ve Stop-Loss yüzdesini tek paragrafta belirt. Türkçe yanıt ver.",
            f"PİYASA VERİSİ:\n{market_brief}\n\nBEAR:\n{bear_report}\n\nANALYST:\n{analyst_report}",
            api_key
        )
        add_log("RISK", f"${symbol} için sermaye ve stop-loss sınırlarını hesapladı.")

        # 4. AJAN: CHIEF OF STAFF (YÖNETİCİ KARAR VERICİ)
        chief_raw = call_llm_agent(
            "Sen CHIEF OF STAFF (Yönetici Ajan) olarak son kararı veriyorsun. Bear, Analyst ve Risk raporlarını incele. "
            "Sadece aşağıdaki geçerli JSON formatında yanıt ver, başka hiçbir metin ekleme:\n"
            '{"decision": "EXECUTE veya VETO", "recommended_size_pct": 6.0, "recommended_sl_pct": 8.0, "summary": "Kararın 1 cümlelik Türkçe gerekçesi"}',
            f"VERİ:\n{market_brief}\n\nBEAR:\n{bear_report}\n\nANALYST:\n{analyst_report}\n\nRISK:\n{risk_report}",
            api_key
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

# --- GENİŞLETİLMİŞ SOLANA HAVUZ TARAYICI (SCOUT) ---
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
        "So11111111111111111111111111
