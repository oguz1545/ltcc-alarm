#!/usr/bin/env python3
"""LTCC (Diyarbakır) METAR/TAF görüş alarmı. Çok kullanıcılı. Sadece Python standart kütüphanesi."""
import datetime
import json
import os
import re
import time
import urllib.request

# ===================== AYARLAR (sadece burayı değiştir) =====================
STATION = "LTCC"

# TEST MODU: True iken ilk çalışmada 9999 m dahil bilgi verir; sonraki
# kontrollerde yeni METAR/SPECI geldiğinde veya görüş değiştiğinde bildirir.
# Eski eşik sistemine dönmek için False yap veya yedek dosyanı yapıştır.
TEST_FOLLOW_ALL_CHANGES = True

# Her kişinin kendi ntfy konusu (topic) olur. Herkes kendi alarmını ve kendi
# AÇ/KAPAT butonunu kullanır, kimse kimseyi etkilemez.
# Konu adları TAHMİN EDİLEMEYECEK uzunlukta ve herkes için FARKLI olmalı.
# "levels": alarm eşikleri (metre). Eşiğin kendisi de dahildir.
DEFAULT_LEVELS = (3000, 2000, 1000)
PEOPLE = [
    {"name": "Ben",       "topic": "ltcc-ben-BURAYA-UZUN-RASTGELE-BIR-SEY-YAZ"},
    # {"name": "Arkadaş 1", "topic": "ltcc-ark1-BURAYA-UZUN-RASTGELE-BIR-SEY-YAZ"},
    # {"name": "Arkadaş 2", "topic": "ltcc-ark2-BURAYA-UZUN-RASTGELE-BIR-SEY-YAZ", "levels": (4000, 2000, 1000)},
]
# ============================================================================

# Konu adları GitHub'ın gizli kasasından (Secret: NTFY_PEOPLE) okunur, böylece kodda görünmez.
_env = os.environ.get("NTFY_PEOPLE", "").strip()
if _env:
    PEOPLE = json.loads(_env)

STATE_FILE = "state.json"
HEARTBEAT_HOUR_UTC = 5             # Türkiye saati ile 08:00 civarı
UA = {"User-Agent": "metar-gorus-alarm/3.0"}
UTC = datetime.timezone.utc
TR_OFFSET = datetime.timedelta(hours=3)


def make_cfg(person):
    t = person["topic"]
    levels = tuple(person.get("levels", DEFAULT_LEVELS))
    return {"name": person["name"], "topic": t, "ack_topic": t + "-ack",
            "ctl_topic": t + "-ctl", "levels": levels, "top": levels[0]}


# ----------------------------------------------------------------- ağ yardımcıları
def http_get(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8", errors="replace")


def act(label, topic, body):
    return {"action": "http", "label": label, "url": f"https://ntfy.sh/{topic}",
            "method": "POST", "body": body, "clear": True}


def ACK(cfg):
    return act("Tamam, gördüm", cfg["ack_topic"], "tamam")


def BTN_ON(cfg):
    return act("Takibi AÇ", cfg["ctl_topic"], "ac")


def BTN_OFF(cfg):
    return act("Takibi KAPAT", cfg["ctl_topic"], "kapat")


def notify(cfg, title, message, priority=3, tags=None, actions=None):
    payload = {"topic": cfg["topic"], "title": title, "message": message,
               "priority": priority, "tags": tags or []}
    if actions:
        payload["actions"] = actions
    req = urllib.request.Request(
        "https://ntfy.sh/", data=json.dumps(payload).encode("utf-8"),
        headers={**UA, "Content-Type": "application/json"}, method="POST")
    urllib.request.urlopen(req, timeout=20).read()


def poll_topic(topic, since):
    """Bir ntfy konusundaki mesajları [(zaman, metin), ...] olarak döndürür."""
    out = []
    try:
        txt = http_get(f"https://ntfy.sh/{topic}/json?poll=1&since={since}")
    except Exception as e:
        print("ntfy okuma hatası:", e)
        return out
    for line in txt.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            j = json.loads(line)
        except ValueError:
            continue
        if j.get("event") == "message":
            out.append((int(j.get("time", 0)), (j.get("message") or "").strip().lower()))
    return sorted(out)


def check_ack(cfg, since_epoch):
    return len(poll_topic(cfg["ack_topic"], since_epoch)) > 0


# ----------------------------------------------------------------- METAR / TAF çekme
def _obs_key(report, now):
    """Rapordaki DDHHMMZ gözlem zamanını gerçek UTC zamanına çevirir."""
    m = re.search(r"\b(\d{2})(\d{2})(\d{2})Z\b", report)
    if not m:
        return None
    return abs_time((int(m[1]), int(m[2]), int(m[3])), now)


def get_metar():
    """İki kaynaktan da okur, TAF satırlarını eler ve EN YENİ gözlemi döndürür."""
    now = datetime.datetime.now(UTC)
    reports = []
    try:
        txt = http_get(f"https://aviationweather.gov/api/data/metar?ids={STATION}&format=raw&hours=3")
        reports += re.findall(rf"{STATION} \d{{6}}Z[^\n]*", txt)
    except Exception as e:
        print("Resmi METAR kaynağı hatası:", e)
    try:
        html = http_get(f"https://tr.allmetsat.com/metar-taf/turkiye.php?icao={STATION}")
        reports += re.findall(rf"{STATION} \d{{6}}Z[^\n<]*", html)
    except Exception as e:
        print("Yedek METAR kaynağı hatası:", e)
    best, best_t = None, None
    for r in reports:
        r = r.strip()
        parts = r.split()
        if len(parts) > 2 and re.fullmatch(r"\d{4}/\d{4}", parts[2]):
            continue                                   # bu bir TAF, METAR değil
        t = _obs_key(r, now)
        if t is None or t > now + datetime.timedelta(hours=1):
            continue
        if best_t is None or t > best_t:
            best, best_t = r, t
    if not best:
        raise RuntimeError("METAR bulunamadı")
    return best


def get_taf():
    try:
        txt = " ".join(http_get(
            f"https://aviationweather.gov/api/data/taf?ids={STATION}&format=raw").split())
        m = re.search(rf"{STATION} \d{{6}}Z \d{{4}}/\d{{4}}.*", txt)
        if m:
            return m.group(0).strip()
    except Exception as e:
        print("Resmi TAF kaynağı hatası:", e)
    try:
        html = http_get(f"https://tr.allmetsat.com/metar-taf/turkiye.php?icao={STATION}")
        m = re.search(rf"{STATION} \d{{6}}Z \d{{4}}/\d{{4}}[^\n<]*", html)
        if m:
            return m.group(0).strip()
    except Exception as e:
        print("Yedek TAF kaynağı hatası:", e)
    return None


# ----------------------------------------------------------------- ayrıştırma
def vis_from_tokens(tokens):
    """Metre cinsinden en düşük görüş. CAVOK / 9999 -> 10000. Bulunamazsa None."""
    vis = None
    for tok in tokens:
        if tok in ("RMK", "NOSIG"):
            break
        if tok == "CAVOK":
            return 10000
        if re.fullmatch(r"\d{4}", tok) or re.fullmatch(r"\d{4}[NSEW]{1,2}", tok):
            v = int(tok[:4])
            vis = v if vis is None else min(vis, v)
    return vis


def parse_visibility(metar):
    return vis_from_tokens(metar.split()[2:])


def obs_tr_time(obs_tok, now):
    """DDHHMMZ gözlem saatini TSİ (HH.MM) formatına çevirir."""
    m = re.fullmatch(r"(\d{2})(\d{2})(\d{2})Z", obs_tok)
    if not m:
        return obs_tok
    dd, hh, mm = int(m[1]), int(m[2]), int(m[3])
    best = None
    for off in (0, 1, -1):
        y, mo = now.year, now.month + off
        if mo == 13:
            y, mo = y + 1, 1
        if mo == 0:
            y, mo = y - 1, 12
        try:
            c = datetime.datetime(y, mo, dd, tzinfo=UTC) + datetime.timedelta(hours=hh, minutes=mm)
        except ValueError:
            continue
        if best is None or abs(c - now) < abs(best - now):
            best = c
    if best is None:
        return obs_tok
    return (best + TR_OFFSET).strftime("%H.%M")


def parse_taf(taf):
    """TAF'ı gruplara böler: BASE, BECMG, TEMPO, FM, PROB."""
    toks = [t for t in taf.replace("=", " ").split() if t not in ("TAF", "AMD", "COR")]
    if STATION in toks:
        toks = toks[toks.index(STATION) + 1:]
    groups, cur = [], None

    def new(typ, prob="", start=None, end=None, raw=""):
        return {"type": typ, "prob": prob, "start": start, "end": end, "raw": raw, "toks": []}

    for tok in toks:
        m = re.fullmatch(r"(\d{2})(\d{2})/(\d{2})(\d{2})", tok)
        if m:
            s, e = (int(m[1]), int(m[2]), 0), (int(m[3]), int(m[4]), 0)
            if cur is None:
                cur = new("BASE", start=s, end=e, raw=tok)
            elif cur["start"] is None:
                cur["start"], cur["end"], cur["raw"] = s, e, tok
            continue
        if cur is None:        # yayın zamanı (061040Z) vb.
            continue
        if tok in ("BECMG", "TEMPO"):
            if cur["type"] == "PROB" and cur["start"] is None and not cur["toks"]:
                cur["type"] = tok
                continue
            groups.append(cur)
            cur = new(tok)
            continue
        if re.fullmatch(r"PROB\d\d", tok):
            groups.append(cur)
            cur = new("PROB", prob=tok)
            continue
        m = re.fullmatch(r"FM(\d{2})(\d{2})(\d{2})", tok)
        if m:
            groups.append(cur)
            cur = new("FM", start=(int(m[1]), int(m[2]), int(m[3])), raw=tok)
            continue
        cur["toks"].append(tok)
    if cur:
        groups.append(cur)
    return groups


def abs_time(t, now):
    """(gün, saat, dakika) -> now'a en yakın gerçek UTC zamanı."""
    dd, hh, mm = t
    best = None
    for off in (0, 1, -1):
        y, mo = now.year, now.month + off
        if mo == 13:
            y, mo = y + 1, 1
        if mo == 0:
            y, mo = y - 1, 12
        try:
            c = datetime.datetime(y, mo, dd, tzinfo=UTC) + datetime.timedelta(hours=hh, minutes=mm)
        except ValueError:
            continue
        if best is None or abs(c - now) < abs(best - now):
            best = c
    return best


def tr_str(dt):
    return (dt + TR_OFFSET).strftime("%d.%m %H:%M")


LABELS = {"BASE": "Ana tahmin", "BECMG": "Kademeli değişim", "TEMPO": "Geçici",
          "FM": "Değişim", "PROB": "Olasılık"}


def taf_low_groups(taf, now, top):
    out = []
    for g in parse_taf(taf):
        vis = vis_from_tokens(g["toks"])
        if vis is None or vis > top or g["start"] is None:
            continue
        start = abs_time(g["start"], now)
        end = abs_time(g["end"], now) if g["end"] else None
        if end is not None and end < now:
            continue                     # süresi geçmiş
        label = LABELS.get(g["type"], g["type"])
        if g["prob"]:
            label = (f"%{g['prob'][4:]} olasılık" if g["type"] == "PROB"
                     else f"%{g['prob'][4:]} olasılıkla {label.lower()}")
        when = f"{tr_str(start)} – {tr_str(end)}" if end else f"{tr_str(start)} itibarıyla"
        out.append({
            "key": f"{g['type']}|{g['prob']}|{g['raw']}|{vis}",
            "vis": vis,
            "line": f"• {label}: görüş {vis} m — {when}",
        })
    return out


# ----------------------------------------------------------------- mesaj biçimleme
def format_vis_message(vis, metar=None, taf=None, top=None, note=None):
    """Önce anlık görüş, sonra varsa TAF beklentisi, en altta ham METAR/TAF."""
    lines = [f"Şu anda anlık görüş: {vis} m" if vis is not None else "Şu anda anlık görüş: bilinmiyor"]
    if note:
        lines.append(note)
    if taf and top is not None:
        lows = taf_low_groups(taf, datetime.datetime.now(UTC), top)
        if lows:
            lines.append("")
            lines.append("Beklenen görüş (TAF - TSİ):")
            lines.extend(item["line"] for item in lows)
    if metar:
        lines.append("")
        lines.append(metar)
    if taf and not metar:
        lines.append("")
        lines.append(taf)
    return "\n".join(lines)


# ----------------------------------------------------------------- durum dosyası (kişi başına)
def default_state():
    return {"enabled": True, "ctl_ts": 0, "level": 0, "acked": False,
            "alert_start": 0, "last_obs": "", "last_vis": 99999, "hb": "", "taf_keys": []}


def load_all():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def save_all(data):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True, ensure_ascii=False)


# ----------------------------------------------------------------- açma / kapama
def apply_commands(cfg, state):
    since = str(state["ctl_ts"] + 1) if state["ctl_ts"] else "12h"
    result = None
    for t, msg in poll_topic(cfg["ctl_topic"], since):
        if t <= state["ctl_ts"]:
            continue
        state["ctl_ts"] = t
        if msg in ("ac", "aç", "on", "aktif", "başlat", "baslat"):
            result = True
        elif msg in ("kapat", "off", "kapa", "durdur"):
            result = False
    if result is not None and result != state["enabled"]:
        state["enabled"] = result
        if result:
            notify(cfg, "Takip AÇIK",
                   f"{STATION} görüş takibi açıldı (eşik {cfg['top']} m).",
                   3, ["white_check_mark"], [BTN_OFF(cfg)])
        else:
            state["level"], state["acked"] = 0, False
            notify(cfg, "Takip KAPALI", "Görüş takibi kapatıldı. Açmak için butona bas.",
                   3, ["zzz"], [BTN_ON(cfg)])


# ----------------------------------------------------------------- günlük mesaj
def heartbeat(cfg, state, metar=None, vis=None, taf=None):
    now = datetime.datetime.now(UTC)
    today = now.strftime("%Y-%m-%d")
    if now.hour < HEARTBEAT_HOUR_UTC or state["hb"] == today:
        return
    if state["enabled"]:
        msg = format_vis_message(
            vis, metar=metar, taf=taf, top=cfg["top"],
            note=f"Takip AÇIK (eşik {cfg['top']} m)."
        )
        notify(cfg, "Sistem çalışıyor", msg, 2, ["white_check_mark"], [BTN_OFF(cfg)])
        state["hb"] = today
    # Takip kapalıyken hiçbir bildirim gönderilmez.


# ----------------------------------------------------------------- METAR mantığı
def level_of(vis, levels):
    """0 = hepsinin üstünde, 1 = 1. eşik ve altı (3000), 2 = 2. eşik (2000), 3 = 3. eşik (1000)."""
    return sum(1 for t in levels if vis <= t)


def send_alert(cfg, prefix, vis, metar, taf=None):
    lvl = level_of(vis, cfg["levels"])
    msg = format_vis_message(
        vis, metar=metar, taf=taf, top=cfg["top"],
        note=f"Eşik bilgisi: {cfg['levels'][lvl - 1]} m ve altı."
    )
    notify(cfg, f"{STATION} {prefix}: {vis} m", msg, 5, ["warning", "fog"], [ACK(cfg)])


def handle_metar(cfg, state, metar, vis, taf=None):
    levels = cfg["levels"]
    obs = metar.split()[1]
    now_dt = datetime.datetime.now(UTC)
    if state["last_obs"]:
        last_dt, obs_dt = _obs_key(state["last_obs"], now_dt), _obs_key(obs, now_dt)
        if last_dt and obs_dt and obs_dt < last_dt:
            print("Eski/bayat METAR yoksayıldı:", obs, "(son işlenen:", state["last_obs"], ")")
            return
    new_metar = obs != state["last_obs"]

    if TEST_FOLLOW_ALL_CHANGES:
        tr_clock = obs_tr_time(obs, now_dt)
        first_run = not state["last_obs"]
        vis_changed = (not first_run) and (vis != state["last_vis"])

        if first_run:
            msg = format_vis_message(
                vis, metar=metar, taf=taf, top=cfg["top"],
                note=f"İlk kontrol (METAR saati TSİ {tr_clock})."
            )
            notify(cfg, f"{STATION} ilk durum: {vis} m", msg, 3, ["eyes"], [ACK(cfg)])
        elif new_metar:
            msg = format_vis_message(
                vis, metar=metar, taf=taf, top=cfg["top"],
                note=f"Yeni METAR/SPECI (TSİ {tr_clock})."
            )
            notify(cfg, f"{STATION} yeni METAR ({tr_clock}): {vis} m", msg, 4, ["eyes"], [ACK(cfg)])
        elif vis_changed:
            msg = format_vis_message(
                vis, metar=metar, taf=taf, top=cfg["top"],
                note=f"Görüş değişti (önceki: {state['last_vis']} m, TSİ {tr_clock})."
            )
            notify(cfg, f"{STATION} görüş değişti: {vis} m", msg, 4, ["warning"], [ACK(cfg)])

        state.update(last_obs=obs, last_vis=vis, level=0, acked=False)
        return

    lvl = level_of(vis, levels)
    old = state["level"]
    now_ts = int(time.time())
    sent = False

    if lvl == 0:
        if old > 0:
            msg = format_vis_message(
                vis, metar=metar, taf=taf, top=cfg["top"],
                note=f"Görüş {levels[0]} m'nin üstüne çıktı."
            )
            notify(cfg, f"{STATION} görüş düzeldi: {vis} m", msg, 3, ["white_check_mark"])
        state.update(level=0, acked=False)
    else:
        if lvl > old:                                   # bir alt banda düştü
            send_alert(cfg, "GÖRÜŞ DÜŞTÜ", vis, metar, taf=taf)
            state.update(acked=False, alert_start=now_ts)
            sent = True
        elif lvl < old:                                 # üst banda yükseldi, hâlâ eşiğin altında
            msg = format_vis_message(
                vis, metar=metar, taf=taf, top=cfg["top"],
                note=f"Görüş {levels[lvl]} m'nin üstüne çıktı (şu an {levels[lvl - 1]} m ve altı)."
            )
            notify(cfg, f"{STATION} görüş yükseldi: {vis} m", msg, 3, ["information_source"])
            sent = True
        elif new_metar and lvl == len(levels) and vis != state["last_vis"]:
            # en alt bantta her değişim bildirilir
            if vis < state["last_vis"]:
                send_alert(cfg, "GÖRÜŞ DAHA DA DÜŞTÜ", vis, metar, taf=taf)
                state.update(acked=False, alert_start=now_ts)
            else:
                msg = format_vis_message(
                    vis, metar=metar, taf=taf, top=cfg["top"],
                    note=f"Önceki görüş: {state['last_vis']} m."
                )
                notify(cfg, f"{STATION} görüş yükseldi: {vis} m", msg, 3, ["information_source"])
            sent = True
        state["level"] = lvl

        if not sent and not state["acked"]:             # onaylanana kadar 10 dk'da bir tekrar
            if check_ack(cfg, state["alert_start"]):
                state["acked"] = True
            else:
                send_alert(cfg, "GÖRÜŞ HÂLÂ DÜŞÜK", vis, metar, taf=taf)

    state.update(last_obs=obs, last_vis=vis)


def handle_taf(cfg, state, taf, cur_vis=None):
    now = datetime.datetime.now(UTC)
    new = [a for a in taf_low_groups(taf, now, cfg["top"]) if a["key"] not in state["taf_keys"]]
    if not new:
        return
    low = min(a["vis"] for a in new)
    lines = [
        f"Şu anda anlık görüş: {cur_vis} m" if cur_vis is not None else "Şu anda anlık görüş: kontrol edilmedi",
        "",
        "Beklenen görüş (TAF - TSİ):",
    ]
    lines.extend(a["line"] for a in new)
    lines.append("")
    lines.append(taf)
    notify(cfg, f"{STATION} TAF BEKLENTİSİ: görüş {low} m", "\n".join(lines), 4, ["crystal_ball"])
    state["taf_keys"] = (state["taf_keys"] + [a["key"] for a in new])[-60:]


# ----------------------------------------------------------------- ana akış
def main():
    cfgs = [make_cfg(p) for p in PEOPLE]

    if os.environ.get("TEST") == "1":
        for cfg in cfgs:
            notify(cfg, "Test bildirimi", "Alarm sistemi çalışıyor. Butonları deneyebilirsin.",
                   5, ["white_check_mark"], [ACK(cfg), BTN_ON(cfg), BTN_OFF(cfg)])
        print("Test bildirimleri gönderildi:", [c["name"] for c in cfgs])
        return

    data = load_all()
    for cfg in cfgs:
        data.setdefault(cfg["name"], default_state())
        data[cfg["name"]] = {**default_state(), **data[cfg["name"]]}

    cache = {}

    def metar_vis():
        if "m" not in cache:
            try:
                metar = get_metar()
                cache["m"] = (metar, parse_visibility(metar))
                print("METAR:", metar, "| görüş (m):", cache["m"][1])
            except Exception as e:
                print("METAR alınamadı:", e)
                cache["m"] = (None, None)
        return cache["m"]

    def taf_text():
        if "t" not in cache:
            cache["t"] = get_taf()
            print("TAF:", cache["t"])
        return cache["t"]

    for cfg in cfgs:
        state = data[cfg["name"]]
        try:
            apply_commands(cfg, state)
            if not state["enabled"]:
                print(cfg["name"], ": takip kapalı.")
                heartbeat(cfg, state)
                continue
            metar, vis = metar_vis()
            taf = taf_text()
            if metar is None:
                continue
            heartbeat(cfg, state, metar, vis, taf=taf)
            if vis is not None:
                handle_metar(cfg, state, metar, vis, taf=taf)
            if taf:
                handle_taf(cfg, state, taf, cur_vis=vis)
        except Exception as e:
            print(cfg["name"], ": hata:", e)

    save_all(data)


if __name__ == "__main__":
    main()
