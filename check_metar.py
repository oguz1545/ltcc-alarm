#!/usr/bin/env python3
"""LTCC (Diyarbakır) kötü hava (görüş) alarmı + aktif METAR/SPECI/TAF + MGM meydan ihbar takibi."""
import datetime
import html as html_lib
import json
import os
import re
import time
import unicodedata
import urllib.parse
import urllib.request

# ===================== AYARLAR (nadiren değişir) =====================
STATION = "LTCC"
TARGET_AIRPORT = "DİYARBAKIR"
MGM_WARNING_URL = "https://hezarfen.mgm.gov.tr/UyariMeydan/Default.aspx"
LEVELS = (3000, 2000, 1000)        # Eşikler (metre). Eşiğin kendisi de DAHİLDİR (3000 m = alarm).
REPEAT_MIN_SECONDS = 270           # Onaylanmayan alarm bildirimi ~5 dk'da bir tekrar edilir
HEARTBEAT_HOURS_UTC = (5, 14)      # Yönetici konusuna günde 2 kez "çalışıyor" (TSİ 08:00 ve 17:00)
FAIL_ALERT_COUNT = 10              # Veri art arda bu kadar kez alınamazsa yöneticiye yüksek öncelikli uyarı
HOURLY_ALIVE_TO = "alarm"          # Saatlik "alarm sistemi aktif" mesajı: "alarm" = ortak konu (herkes görür), "admin" = sadece yönetici, "off" = kapalı
MGM_CHECK_SECONDS = 240            # MGM ihbar sayfası en sık bu aralıkla kontrol edilir (siteyi yormamak için)
MGM_FAIL_ALERT = 15                # MGM sayfası art arda bu kadar kez okunamazsa yöneticiye 1 kez haber ver
# =====================================================================

def _legacy_topic():
    try:
        return json.loads(os.environ.get("NTFY_PEOPLE", "") or "[]")[0]["topic"]
    except Exception:
        return ""


ALARM_TOPIC = (os.environ.get("NTFY_ALARM_TOPIC", "").strip() or _legacy_topic()
               or "ltcc-3k-BURAYA-UZUN-RASTGELE-BIR-SEY-YAZ")
ADMIN_TOPIC = os.environ.get("NTFY_ADMIN_TOPIC", "").strip()
FEED_TOPIC = os.environ.get("NTFY_FEED_TOPIC", "").strip()
ACK_TOPIC = ALARM_TOPIC + "-ack"   # "Tamam👍" butonu buraya yazar (abone olmana gerek yok)

TOP = LEVELS[0]
STATE_FILE = "state.json"
STATE_KEY = "alarm"
UA = {"User-Agent": "metar-gorus-alarm/4.4"}
UTC = datetime.timezone.utc
TR_OFFSET = datetime.timedelta(hours=3)


def is_system_enabled():
    val = os.environ.get("SYSTEM_ENABLED", "true").strip().lower()
    return val not in ("0", "false", "no", "off", "kapali", "kapalı")


# ----------------------------------------------------------------- ağ yardımcıları
def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        charset = r.headers.get_content_charset() or "utf-8"
    try:
        return raw.decode(charset)
    except (UnicodeDecodeError, LookupError):
        return raw.decode("cp1254", errors="replace")      # Türkçe eski sayfalar için


def ACK_BTN():
    return {"action": "http", "label": "Tamam👍", "url": f"https://ntfy.sh/{ACK_TOPIC}",
            "method": "POST", "body": "tamam", "clear": True}


def notify(topic, title, message, priority=3, tags=None, actions=None, click=None):
    if not topic:
        return
    payload = {"topic": topic, "title": title,
               "message": message.encode("utf-8")[:3900].decode("utf-8", errors="ignore"),
               "priority": priority, "tags": tags or []}
    if actions:
        payload["actions"] = actions
    if click:
        payload["click"] = click
    req = urllib.request.Request(
        "https://ntfy.sh/", data=json.dumps(payload).encode("utf-8"),
        headers={**UA, "Content-Type": "application/json"}, method="POST")
    urllib.request.urlopen(req, timeout=20).read()


def check_ack(since_epoch):
    """Biri 'Tamam👍'a bastı mı? (basılınca ack konusuna mesaj düşer)"""
    try:
        txt = http_get(f"https://ntfy.sh/{ACK_TOPIC}/json?poll=1&since={since_epoch}")
    except Exception as e:
        print("Onay kontrol hatası:", e)
        return False
    for line in txt.splitlines():
        try:
            if json.loads(line).get("event") == "message":
                return True
        except ValueError:
            pass
    return False


def already_sent(topic, needle, title_has=None, title_not=None, window=3600):
    """Son 1 saatte bu konuya, içinde `needle` geçen aynı bildirim zaten gönderilmiş mi?
    (İki çalışma üst üste binse ya da durum dosyası eski kalsa bile çift bildirimi engeller.)"""
    if not topic or not needle:
        return False
    try:
        txt = http_get(f"https://ntfy.sh/{topic}/json?poll=1&since={int(time.time()) - window}", timeout=10)
    except Exception as e:
        print("Çift bildirim kontrolü yapılamadı:", e)
        return False
    for line in txt.splitlines():
        try:
            j = json.loads(line)
        except ValueError:
            continue
        if j.get("event") != "message":
            continue
        title, body = j.get("title", "") or "", j.get("message", "") or ""
        if needle not in body:
            continue
        if title_has and title_has not in title:
            continue
        if title_not and title_not in title:
            continue
        return True
    return False


# ----------------------------------------------------------------- zaman yardımcıları
def utcnow():
    return datetime.datetime.now(UTC)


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


def _obs_key(report, now):
    """Rapordaki ilk DDHHMMZ zamanını gerçek UTC zamanına çevirir."""
    m = re.search(r"\b(\d{2})(\d{2})(\d{2})Z\b", report)
    if not m:
        return None
    return abs_time((int(m[1]), int(m[2]), int(m[3])), now)


def tr_str(dt):
    return (dt + TR_OFFSET).strftime("%d.%m %H:%M")


# ----------------------------------------------------------------- METAR / TAF / İHBAR çekme
def get_metar():
    """İki kaynaktan okur, TAF satırlarını eler, EN YENİ gözlemi (METAR/SPECI) döndürür."""
    now = utcnow()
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
            continue
        t = _obs_key(r, now)
        if t is None or t > now + datetime.timedelta(hours=1):
            continue
        if best_t is None or t > best_t:
            best, best_t = r, t
    if not best:
        raise RuntimeError("METAR bulunamadı")
    return best


def get_taf():
    """İki kaynaktan okur, en yeni yayınlanan TAF'ı döndürür. Hiçbiri yoksa None."""
    now = utcnow()
    cands = []
    try:
        txt = " ".join(http_get(
            f"https://aviationweather.gov/api/data/taf?ids={STATION}&format=raw").split())
        idx = [m.start() for m in re.finditer(rf"{STATION} \d{{6}}Z \d{{4}}/\d{{4}}", txt)]
        for i, s in enumerate(idx):
            seg = txt[s:(idx[i + 1] if i + 1 < len(idx) else len(txt))]
            cands.append(re.sub(r"\s*\bTAF(?: AMD| COR)?\s*$", "", seg).strip())
    except Exception as e:
        print("Resmi TAF kaynağı hatası:", e)
    try:
        html = http_get(f"https://tr.allmetsat.com/metar-taf/turkiye.php?icao={STATION}")
        cands += [c.strip() for c in re.findall(rf"{STATION} \d{{6}}Z \d{{4}}/\d{{4}}[^\n<]*", html)]
    except Exception as e:
        print("Yedek TAF kaynağı hatası:", e)
    best, best_t = None, None
    for c in cands:
        t = _obs_key(c, now)
        if t is None:
            continue
        if best_t is None or t > best_t:
            best, best_t = c, t
    return best


def _clean_html_cell(cell_html):
    txt = re.sub(r"<[^>]+>", " ", cell_html)
    txt = html_lib.unescape(txt)
    return re.sub(r"\s+", " ", txt).strip()


def _norm(text):
    """Türkçe harfleri sadeleştirip küçültür (İ/ı/I farkını yok sayar)."""
    t = (text or "").replace("İ", "i").replace("I", "i").replace("ı", "i").lower()
    return "".join(c for c in unicodedata.normalize("NFKD", t) if not unicodedata.combining(c)).strip()


def _is_checked(cell_html):
    return bool(re.search(r"<input\b[^>]*\bchecked\b", cell_html, re.I))


def mgm_diag(page):
    """MGM sayfasının neden okunamadığını anlamak için özet bilgi."""
    title = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
    visible = re.sub(r"\s+", " ", _clean_html_cell(page))
    m = re.search(r"d\wyarbak", page, re.I)
    around = ""
    if m:
        around = re.sub(r"\s+", " ", page[max(0, m.start() - 350): m.start() + 450])
    return {
        "bayt": len(page.encode("utf-8", errors="replace")),
        "baslik": re.sub(r"\s+", " ", title.group(1)).strip() if title else "(başlık yok)",
        "tr": len(re.findall(r"<tr\b", page, re.I)),
        "td": len(re.findall(r"<td\b", page, re.I)),
        "diyarbakir_geciyor": bool(m),
        "gorunen_metin": visible[:260],
        "ham_parca": around,
    }


def mgm_diag_short(page):
    d = mgm_diag(page)
    return (f"{d['bayt']} bayt, başlık: {d['baslik'][:60]}, <tr>: {d['tr']}, <td>: {d['td']}, "
            f"Diyarbakır metni var mı: {'evet' if d['diyarbakir_geciyor'] else 'hayır'}, "
            f"görünen metin: {d['gorunen_metin'][:120]}")


def get_mgm_warnings():
    """MGM Meydan Uyarı listesi. Dönen: (Diyarbakır ihbarları, okunan toplam ihbar satırı sayısı).
    Sütunlar SAĞDAN sayılır: Meydan | Uyarı Zamanı | Geçerlilik | Uyarı No | Hadise | İptal | Güncelleme."""
    page = http_get(MGM_WARNING_URL, timeout=10)
    out, total = [], 0
    for row in re.split(r"<tr\b[^>]*>", page, flags=re.I)[1:]:
        cells = re.split(r"<t[dh]\b[^>]*>", row, flags=re.I)[1:]
        cells = [re.sub(r"</t[dh]>.*$", "", c, flags=re.S | re.I) for c in cells]
        if len(cells) < 7:
            continue
        vals = [_clean_html_cell(c) for c in cells]
        zaman, peryot = vals[-6], vals[-5]
        if not (re.fullmatch(r"\d{2}/\d{2}/\d{4}\s+\d{2}:\d{2}", zaman)
                and re.fullmatch(r"\d{6}\s*-\s*\d{6}", peryot)):
            continue                                    # başlık ya da ihbar olmayan satır
        total += 1
        if _norm(vals[-7]) != _norm(TARGET_AIRPORT):
            continue
        link = re.search(r"""href=["']([^"']*FrmUyariTek\.aspx\?id=(\d+)[^"']*)["']""", row, re.I)
        url = urllib.parse.urljoin(MGM_WARNING_URL, html_lib.unescape(link.group(1))) if link else None
        iptal, guncelleme = _is_checked(cells[-2]), _is_checked(cells[-1])
        uid = link.group(2) if link else f"{vals[-7]}|{vals[-4]}|{zaman}"
        out.append({
            "key": f"{uid}|{'I' if iptal else '-'}|{'G' if guncelleme else '-'}",
            "url": url, "zaman": zaman, "peryot": re.sub(r"\s+", "", peryot), "uyari_no": vals[-4],
            "hadise": vals[-3], "iptal": iptal, "guncelleme": guncelleme,
        })
    if total == 0:
        raise RuntimeError("ihbar tablosu okunamadı | " + mgm_diag_short(page))
    return out, total


def get_mgm_detail(url):
    """Detay sayfasındaki 'Açıklama' metnini döndürür (bulunamazsa None)."""
    try:
        txt = _clean_html_cell(http_get(url, timeout=10))
    except Exception as e:
        print("MGM detay hatası:", e)
        return None
    m = re.search(r"Açıklama\s*(.*?)\s*Hazırlayan", txt, re.S)
    return m.group(1).strip() if m and m.group(1).strip() else None


def _mgm_times_tr(w, now):
    """Yayın ve geçerlilik zamanlarını TSİ'ye çevirir. Dönen: (yayın metni, geçerlilik metni, bitiş UTC)."""
    yayin = w["zaman"]
    m = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})\s+(\d{2}):(\d{2})", w["zaman"])
    if m:
        dt = datetime.datetime(int(m[3]), int(m[2]), int(m[1]), int(m[4]), int(m[5]), tzinfo=UTC)
        yayin = tr_str(dt)
    gecerlilik, end = w["peryot"], None
    m = re.fullmatch(r"(\d{2})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})", w["peryot"])
    if m:
        st_ = abs_time((int(m[1]), int(m[2]), int(m[3])), now)
        end = abs_time((int(m[4]), int(m[5]), int(m[6])), now)
        gecerlilik = f"{tr_str(st_)} – {tr_str(end)}"
    return yayin, gecerlilik, end


# ----------------------------------------------------------------- ayrıştırma
def vis_from_tokens(tokens):
    """Metre cinsinden en düşük görüş. CAVOK -> 10000. Bulunamazsa None."""
    vis = None
    for tok in tokens:
        if tok in ("RMK", "NOSIG", "TEMPO", "BECMG"):
            break
        if tok == "CAVOK":
            return 10000
        if re.fullmatch(r"\d{4}", tok) or re.fullmatch(r"\d{4}[NSEW]{1,2}", tok):
            v = int(tok[:4])
            vis = v if vis is None else min(vis, v)
    return vis


def parse_visibility(metar):
    return vis_from_tokens(metar.split()[2:])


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
        if cur is None:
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


WX_RE = re.compile(r"(VC|\+|-)?((?:MI|BC|PR|DR|BL|SH|TS|FZ)*)"
                   r"((?:DZ|RA|SN|SG|IC|PL|GR|GS|UP|BR|FG|FU|VA|DU|SA|HZ|PY|PO|SQ|FC|SS|DS)*)")
WX_DESC = {"MI": "sığ", "BC": "parçalı", "PR": "kısmi", "DR": "sürüklenen",
           "BL": "savrulan", "SH": "sağanak", "FZ": "donan"}
WX_PHEN = {"DZ": "çisenti", "RA": "yağmur", "SN": "kar", "SG": "kar taneleri",
           "IC": "buz kristalleri", "PL": "buz paletleri", "GR": "dolu", "GS": "küçük dolu",
           "UP": "yağış", "BR": "pus", "FG": "sis", "FU": "duman", "VA": "volkanik kül",
           "HZ": "kuru pus", "DU": "toz", "SA": "kum", "FC": "hortum",
           "SS": "kum fırtınası", "DS": "toz fırtınası"}


def decode_wx(tok):
    m = WX_RE.fullmatch(tok)
    if not m or not (m[2] or m[3]):
        return None
    desc = [m[2][i:i + 2] for i in range(0, len(m[2]), 2)]
    phen = [m[3][i:i + 2] for i in range(0, len(m[3]), 2)]
    names = [WX_PHEN[p] for p in phen if p in WX_PHEN]
    mods = [WX_DESC[d] for d in desc if d in WX_DESC]
    if not names and "SH" in desc:
        names = ["yağış"]
    ts = "TS" in desc
    if not names and not ts:
        return None
    inten = {"-": "hafif ", "+": "şiddetli "}.get(m[1] or "", "")
    phen_text = (" ".join(mods) + " " if mods else "") + " ve ".join(names) if names else ""
    if ts:
        text = "gök gürültülü fırtına" if not phen_text else \
            f"gök gürültülü fırtına, {inten}{phen_text}"
        if not phen_text:
            text = inten + text
    else:
        text = inten + phen_text
    if m[1] == "VC":
        text = "civarda " + text
    return text.strip()


LABELS = {"BASE": "ana tahmin", "BECMG": "kademeli değişim", "TEMPO": "geçici",
          "FM": "değişim", "PROB": "olasılık"}


def taf_items(taf, now, top=TOP):
    groups = parse_taf(taf)
    if not groups:
        return []
    taf_end = abs_time(groups[0]["end"], now) if groups[0]["type"] == "BASE" and groups[0]["end"] else None
    changes = sorted(abs_time(g["start"], now) for g in groups
                     if g["type"] in ("BECMG", "FM") and g["start"])
    items = []
    for g in groups:
        if g["start"] is None:
            continue
        start = abs_time(g["start"], now)
        if g["type"] in ("TEMPO", "PROB"):
            end = abs_time(g["end"], now) if g["end"] else None
        else:
            nxt = [c for c in changes if c > start]
            end = nxt[0] if nxt else taf_end
        if end is not None and end < now:
            continue
        vis = vis_from_tokens(g["toks"])
        wx = []
        for t in g["toks"]:
            d = decode_wx(t)
            if d and d not in wx:
                wx.append(d)
        low = vis is not None and vis <= top
        if not low and not wx:
            continue
        label = LABELS.get(g["type"], g["type"])
        if g["prob"]:
            p = g["prob"][4:]
            label = f"%{p} olasılık" if g["type"] == "PROB" else f"%{p} olasılıkla {label}"
        when = f"{tr_str(start)} – {tr_str(end)}" if end else f"{tr_str(start)} itibarıyla"
        parts = ([f"görüş {vis} m"] if vis is not None else []) + wx
        items.append({"key": f"{g['type']}|{g['prob']}|{g['raw']}|{vis}", "vis": vis, "low": low,
                      "line": f"• {when} ({label}): " + ", ".join(parts)})
    return items


def taf_block(taf, now):
    if not taf:
        return ["TAF: alınamadı."]
    items = taf_items(taf, now)
    if not items:
        return ["TAF (TSİ): eşik altı görüş ya da önemli hava olayı beklenmiyor."]
    return ["TAF beklentisi (TSİ):"] + [i["line"] for i in items]


# ----------------------------------------------------------------- mesaj biçimleme
def level_of(vis):
    return sum(1 for t in LEVELS if vis <= t)


ARROW = {"down": "🔴⬇️", "up": "🟢⬆️", "same": "⚪➡️", "none": "⚠️"}
WORD = {"down": "GÖRÜŞ DÜŞTÜ", "up": "GÖRÜŞ YÜKSELDİ", "same": "GÖRÜŞ DEĞİŞMEDİ",
        "none": "GÖRÜŞ EŞİK ALTINDA"}


def dir_of(vis, prev):
    if prev is None:
        return "none"
    return "down" if vis < prev else "up" if vis > prev else "same"


def band_line(vis):
    lvl = level_of(vis)
    if lvl == 0:
        return None
    nxt = f"sonraki eşik: {LEVELS[lvl]} m" if lvl < len(LEVELS) else "son eşik"
    return f"EŞİK: {LEVELS[lvl - 1]} m ve altı • {nxt}"


def build_body(vis, prev, metar, taf, now, extra=None):
    d = dir_of(vis, prev)
    lines = []
    if extra:
        lines += [extra, ""]
    bl = band_line(vis)
    if bl:
        lines.append(bl)
    lines.append(f"GÖRÜŞ: {vis} m {ARROW[d]}" + (f" (önceki: {prev} m)" if prev is not None else ""))
    obs_dt = _obs_key(metar, now)
    lines += ["", f"METAR/SPECI (TSİ {(obs_dt + TR_OFFSET).strftime('%H.%M')}):" if obs_dt else "METAR/SPECI:",
              metar, ""]
    lines += taf_block(taf, now)
    return "\n".join(lines)


def send_alert(vis, prev, metar, taf, repeat=False, topic=None, title_prefix=""):
    now = utcnow()
    d = dir_of(vis, prev)
    title = f"{title_prefix}{ARROW[d]} {STATION} {WORD[d]}: {vis} m"
    body = build_body(vis, prev, metar, taf, now)
    if repeat:
        title = f"⚠️ GÖRMEMİŞ OLABİLİRSİNİZ — {title}"
        body = "Bu uyarı henüz onaylanmadı. Tamam👍 butonuna basılınca tekrarlar durur.\n\n" + body
    notify(topic or ALARM_TOPIC, title, body, 5, [], [ACK_BTN()])


def send_recovery(vis, prev, metar, taf, topic=None, title_prefix=""):
    now = utcnow()
    extra = (f"Görüş {TOP} m'nin üstüne çıktı. Bundan sonra {TOP} m üstündeki yükselişler "
             f"bildirilmez; tekrar {TOP} m ve altına inerse haber verilir.")
    body = build_body(vis, prev, metar, taf, now, extra=extra)
    notify(topic or ALARM_TOPIC, f"{title_prefix}{ARROW['up']} {STATION} GÖRÜŞ DÜZELDİ: {vis} m",
           body, 4, [])


# ----------------------------------------------------------------- durum dosyası
def default_state():
    return {"level": 0, "acked": False, "alert_start": 0, "last_sent": 0, "alert_prev": None,
            "last_obs": "", "last_vis": None, "taf_keys": [], "hb_done": [], "fail": 0,
            "feed_obs": "", "feed_taf": "", "mgm_seen": [], "hourly_ok": "", "mgm_last": 0, "mgm_fail": 0}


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


# ----------------------------------------------------------------- ana mantık
def handle_metar(st, metar, vis, taf):
    now = utcnow()
    obs = metar.split()[1]
    if st["last_obs"]:
        last_dt, obs_dt = _obs_key(st["last_obs"], now), _obs_key(obs, now)
        if last_dt and obs_dt and obs_dt < last_dt:
            print("Eski/bayat rapor yoksayıldı:", obs, "(son işlenen:", st["last_obs"], ")")
            return
    new_report = obs != st["last_obs"]
    lvl, old, prev = level_of(vis), st["level"], st["last_vis"]
    now_ts = int(time.time())

    if lvl == 0:
        if old > 0 and new_report:
            if not already_sent(ALARM_TOPIC, metar, title_has="DÜZELDİ"):
                send_recovery(vis, prev, metar, taf)
        st.update(level=0, acked=False)
        hour_slot = (now + TR_OFFSET).strftime("%Y-%m-%d-%H")
        latest_st = {**default_state(), **load_all().get(STATE_KEY, {})}
        if st.get("hourly_ok") != hour_slot and latest_st.get("hourly_ok") != hour_slot:
            st["hourly_ok"] = hour_slot
            st.update(last_obs=obs, last_vis=vis)
            all_data = load_all()
            all_data[STATE_KEY] = st
            save_all(all_data)
            alive_topic = {"alarm": ALARM_TOPIC, "admin": ADMIN_TOPIC}.get(HOURLY_ALIVE_TO, "")
            alive_mark = f"Kontrol saati: {hour_slot}"
            if not already_sent(alive_topic, alive_mark):
                notify(
                    alive_topic,
                    f"🛡️ {STATION} Alarm Sistemi Aktif",
                    f"Alarm sistemi aktif. Şu anki görüş: {vis} m; {TOP} m ve altına düşerse bilgi verilecek.\n{alive_mark}",
                    2,
                    [],
                )
    else:
        if new_report:
            if not already_sent(ALARM_TOPIC, metar, title_not="GÖRMEMİŞ"):
                send_alert(vis, prev, metar, taf)
            st.update(acked=False, alert_start=now_ts, last_sent=now_ts, alert_prev=prev)
        elif not st["acked"]:
            if check_ack(st["alert_start"]):
                st["acked"] = True
            elif time.time() - st["last_sent"] >= REPEAT_MIN_SECONDS:
                send_alert(vis, st["alert_prev"], metar, taf, repeat=True)
                st["last_sent"] = int(time.time())
        st["level"] = lvl
    st.update(last_obs=obs, last_vis=vis)


def handle_taf(st, taf, cur_vis):
    now = utcnow()
    items = taf_items(taf, now)
    new = [a for a in items if a["low"] and a["key"] not in st["taf_keys"]]
    if not new:
        return
    low = min(a["vis"] for a in new)
    taf_mark = f"TAF yayını: {(taf.split() + ['', ''])[1]}"
    lines = [f"Şu anda anlık görüş: {cur_vis} m" if cur_vis is not None else "", "",
             "TAF beklentisi (TSİ):"] + [a["line"] for a in items] + ["", taf_mark]
    if not already_sent(ALARM_TOPIC, taf_mark, title_has="TAF:"):
        notify(ALARM_TOPIC, f"🔮 {STATION} TAF: görüş {low} m bekleniyor", "\n".join(lines).strip(), 4, [])
    st["taf_keys"] = (st["taf_keys"] + [a["key"] for a in new])[-60:]


def handle_active_feed(st, metar, vis, taf):
    """Her yeni METAR/SPECI veya TAF güncellemesinde (butonsuz/tekrarsız) bildirim gönderir."""
    if not FEED_TOPIC:
        return
    now = utcnow()
    obs = metar.split()[1]
    taf_norm = (taf or "").strip()
    new_obs = obs != st.get("feed_obs", "")
    if new_obs and st.get("feed_obs"):                  # kaynak eski bir raporu döndürdüyse yoksay
        a_, b_ = _obs_key(st["feed_obs"], now), _obs_key(obs, now)
        if a_ and b_ and b_ < a_:
            new_obs = False
    taf_id = " ".join(taf_norm.split()[:3])             # "LTCC 071040Z 0712/0812": yazım farkları tekrar bildirim üretmesin
    new_taf = bool(taf_id) and taf_id != st.get("feed_taf", "")
    if not new_obs and not new_taf:
        return

    obs_dt = _obs_key(metar, now)
    obs_str = (obs_dt + TR_OFFSET).strftime("%H.%M") if obs_dt else obs
    lines = [
        f"GÖRÜŞ: {vis} m",
        "",
        *taf_block(taf, now),
        "",
        f"METAR/SPECI (TSİ {obs_str}):" if obs_dt else "METAR/SPECI:",
        metar,
    ]
    title = f"📡 {STATION} METAR/TAF: {vis} m"
    feed_mark = f"Kaynak: {obs} • TAF {(taf_norm.split() + ['', ''])[1] or '-'}"
    lines += ["", feed_mark]
    if not already_sent(FEED_TOPIC, feed_mark):
        notify(FEED_TOPIC, title, "\n".join(lines).strip(), 3, [])

    if new_obs:
        st["feed_obs"] = obs
    if new_taf:
        st["feed_taf"] = taf_id


def handle_mgm_ihbar(st):
    """Diyarbakır meydanına yeni ihbar / güncelleme / iptal gelince FEED_TOPIC'e tek seferlik bildirir."""
    if not FEED_TOPIC:
        return
    if time.time() - st.get("mgm_last", 0) < MGM_CHECK_SECONDS:
        return
    st["mgm_last"] = int(time.time())
    try:
        warnings, total = get_mgm_warnings()
        if total == 0:
            raise RuntimeError("ihbar tablosu okunamadı (erişim engelli ya da sayfa yapısı değişmiş olabilir)")
        st["mgm_fail"] = 0
        print(f"MGM ihbar sayfası okundu: toplam {total} satır, Diyarbakır: {len(warnings)}")
    except Exception as e:
        st["mgm_fail"] = st.get("mgm_fail", 0) + 1
        print("MGM meydan uyarı kontrol hatası:", e, "| art arda:", st["mgm_fail"])
        if ADMIN_TOPIC and st["mgm_fail"] == MGM_FAIL_ALERT:
            notify(ADMIN_TOPIC, "⚠️ MGM ihbar sayfası okunamıyor",
                   f"Art arda {MGM_FAIL_ALERT} kez okunamadı: {e}", 3, [])
        return

    seen = st.get("mgm_seen", [])
    now = utcnow()
    fresh = []
    for w in warnings:
        if w["key"] in seen:
            continue
        _, _, end = _mgm_times_tr(w, now)
        if end is not None and end < now - datetime.timedelta(hours=1):
            continue                                    # süresi çoktan bitmiş eski kayıt
        fresh.append(w)

    for w in fresh:
        yayin, gecerlilik, _ = _mgm_times_tr(w, now)
        tag = "İPTAL" if w["iptal"] else "GÜNCELLEME" if w["guncelleme"] else "YENİ"
        detail = get_mgm_detail(w["url"]) if w["url"] else None
        hadise = w["hadise"] or "Belirtilmemiş"
        lines = [f"Diyarbakır meydanına meteorolojik ihbar ({tag}).",
                 f"Hadise: {hadise}",
                 f"Geçerlilik (TSİ): {gecerlilik}",
                 f"Yayın (TSİ): {yayin}",
                 f"Uyarı No: {w['uyari_no']}"]
        lines.append(f"Açıklama: {detail}" if detail else "Açıklama okunamadı; ayrıntı için bildirime dokunun.")
        mgm_mark = f"Kayıt: {w['key']}"
        lines += ["", mgm_mark]
        if not already_sent(FEED_TOPIC, mgm_mark, window=6 * 3600):
            notify(FEED_TOPIC, f"🚨 DİYARBAKIR MGM İHBAR ({tag}): {hadise}", "\n".join(lines), 4, [], click=w["url"])
    if fresh:
        st["mgm_seen"] = (seen + [w["key"] for w in fresh])[-80:]


def heartbeat(st, metar, vis):
    if not ADMIN_TOPIC:
        return
    now = utcnow()
    today = now.strftime("%Y-%m-%d")
    due = [h for h in HEARTBEAT_HOURS_UTC if now.hour >= h]
    if not due:
        return
    slot = f"{today}-{max(due)}"
    if slot in st["hb_done"]:
        return
    mark = f"Kontrol: {slot}"
    if not already_sent(ADMIN_TOPIC, mark, window=6 * 3600):
        notify(ADMIN_TOPIC, "✅ Sistem çalışıyor",
               f"{STATION} görüş alarmı aktif (eşik {TOP} m).\nSon görüş: {vis} m, seviye: {level_of(vis)}.\n{metar}\n{mark}",
               2, [])
    st["hb_done"] = (st["hb_done"] + [x for x in (f"{today}-{h}" for h in due) if x not in st["hb_done"]])[-6:]


def run_mgm_diagnostic():
    topic = ADMIN_TOPIC or ALARM_TOPIC
    try:
        page = http_get(MGM_WARNING_URL, timeout=15)
    except Exception as e:
        notify(topic, "🔎 MGM teşhis: sayfaya ULAŞILAMADI", f"Hata: {e}", 3, [])
        print("MGM sayfasına ulaşılamadı:", e)
        return
    d = mgm_diag(page)
    try:
        warnings, total = get_mgm_warnings()
        sonuc = f"OKUNDU: toplam {total} ihbar satırı, Diyarbakır: {len(warnings)}"
        for w in warnings[:3]:
            sonuc += f"\n • No {w['uyari_no']} | {w['hadise']} | {w['peryot']} | iptal={w['iptal']} güncelleme={w['guncelleme']}"
        baslik = "🔎 MGM teşhis: OKUNDU ✅"
    except Exception as e:
        sonuc, baslik = f"OKUNAMADI: {e}", "🔎 MGM teşhis: OKUNAMADI ❌"
    msg = (f"{sonuc}\n\nSayfa: {d['bayt']} bayt\nBaşlık: {d['baslik']}\n<tr>: {d['tr']}  <td>: {d['td']}\n"
           f"'Diyarbakır' metni var mı: {'evet' if d['diyarbakir_geciyor'] else 'hayır'}\n\n"
           f"Görünen metin:\n{d['gorunen_metin']}\n\nHam parça (Diyarbakır çevresi):\n{d['ham_parca'] or '-'}")
    notify(topic, baslik, msg, 3, [])
    print(baslik)


MGM_XML_URL = "https://hezarfen.mgm.gov.tr/UyariMeydan/xmlGetir.ashx?dosya=MeydanUyariSistemi.xml"
MGM_JS_URL = "https://hezarfen.mgm.gov.tr/UyariMeydan/MydnUyrJs.js?v=1.0"


def run_mgm_xml_discovery():
    """MGM ihbar verisinin XML yapısını (alan adlarını) yönetici konusuna yazar."""
    topic = ADMIN_TOPIC or ALARM_TOPIC
    try:
        xml = http_get(MGM_XML_URL, timeout=15)
    except Exception as e:
        notify(topic, "🔎 MGM XML: ulaşılamadı", f"Hata: {e}", 3, [])
        return
    counts = {}
    for t in re.findall(r"<([A-Za-z_][\w\-.:]*)[\s>/]", xml):
        counts[t] = counts.get(t, 0) + 1
    tags = ", ".join(f"{k}:{v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1])[:25])
    head = re.sub(r"\s+", " ", xml[:900])
    m = re.search(r"d\wyarbak", xml, re.I)
    around = re.sub(r"\s+", " ", xml[max(0, m.start() - 800): m.start() + 800]) if m else "(Diyarbakır geçmiyor)"
    notify(topic, "🔎 MGM XML 1/2: veri",
           f"{len(xml.encode('utf-8', errors='replace'))} bayt\nEtiketler: {tags}\n\nBaşlangıç:\n{head}\n\nDiyarbakır çevresi:\n{around}", 3, [])
    try:
        js = http_get(MGM_JS_URL, timeout=15)
    except Exception as e:
        notify(topic, "🔎 MGM XML 2/2: betik alınamadı", f"Hata: {e}", 3, [])
        return
    parts = []
    for key, size in (("dosyaAdi =", 220), ("kokNode", 220), ("MydnUyrJs.teklhbar = function", 2400)):
        i = js.find(key)
        parts.append(f"[{key}]\n" + (re.sub(r"\s+", " ", js[max(0, i - 60): i + size]) if i >= 0 else "(yok)"))
    notify(topic, "🔎 MGM XML 2/2: betik", "\n\n".join(parts), 3, [])
    print("MGM XML keşif mesajları gönderildi.")


def run_mgm_discovery():
    """Tablonun JavaScript ile nereden yüklendiğini bulur ve sonucu yönetici konusuna yazar."""
    topic = ADMIN_TOPIC or ALARM_TOPIC
    try:
        page = http_get(MGM_WARNING_URL, timeout=15)
    except Exception as e:
        notify(topic, "🔎 MGM keşif: sayfaya ulaşılamadı", f"Hata: {e}", 3, [])
        return
    m = re.search(r"getirDosya", page)
    inline = re.sub(r"\s+", " ", page[max(0, m.start() - 250): m.start() + 700]) if m else "(getirDosya çağrısı yok)"
    srcs = re.findall(r"""<script[^>]+src=["']([^"']+)["']""", page, re.I)
    notify(topic, "🔎 MGM keşif 1/2: sayfa",
           "Sayfadaki betikler:\n" + "\n".join(f"- {x}" for x in srcs[:15]) +
           "\n\nSatır içi çağrı:\n" + inline, 3, [])
    cand = [u for u in srcs if re.search(r"uyr|mydn|meydan", u, re.I)] or srcs
    parts = []
    for u in cand[:3]:
        full = urllib.parse.urljoin(MGM_WARNING_URL, html_lib.unescape(u))
        try:
            js = http_get(full, timeout=15)
        except Exception as e:
            parts.append(f"{full}\nHATA: {e}")
            continue
        i = js.find("getirDosya")
        snippet = re.sub(r"\s+", " ", js[max(0, i - 100): i + 1300]) if i >= 0 else f"(getirDosya yok, {len(js)} bayt)"
        urls = sorted(set(re.findall(r"""["']([^"'\s]*\.(?:aspx|ashx|asmx|json|txt|xml|html?|php|svc)[^"'\s]*)["']""", js, re.I)))[:12]
        parts.append(f"{full} ({len(js)} bayt)\nAdres adayları: {urls}\n{snippet}")
    notify(topic, "🔎 MGM keşif 2/2: betik", "\n\n".join(parts) or "İlgili betik bulunamadı.", 3, [])
    print("MGM keşif mesajları gönderildi.")


def run_tests(mode):
    if mode == "5":
        run_mgm_xml_discovery()
        return
    if mode == "4":
        run_mgm_discovery()
        return
    if mode == "3":
        run_mgm_diagnostic()
        return
    now = utcnow()
    if mode == "1":
        notify(ALARM_TOPIC, "Test bildirimi", "Alarm sistemi çalışıyor. Tamam👍 butonunu deneyebilirsin.",
               5, [], [ACK_BTN()])
        if ADMIN_TOPIC:
            notify(ADMIN_TOPIC, "Yönetici testi", "Yönetici konusu çalışıyor.", 2, [])
        if FEED_TOPIC:
            notify(FEED_TOPIC, "Aktif METAR/TAF testi", "Aktif METAR/SPECI/TAF ve ihbar kanalı çalışıyor.", 3, [])
        print("Test bildirimleri gönderildi.")
        return
    topic = ADMIN_TOPIC or ALARM_TOPIC
    t0 = now - datetime.timedelta(minutes=40)
    tok = lambda dt: dt.strftime("%d%H%M") + "Z"
    metar = lambda v, wx="": f"{STATION} {tok(t0)} 23004KT {v}{wx} BKN025 08/05 Q1009 NOSIG"
    ts_ = lambda h: (now + datetime.timedelta(hours=h)).strftime("%d%H")
    taf = (f"{STATION} {tok(now - datetime.timedelta(hours=1))} {ts_(-1)}/{ts_(23)} 23006KT 9999 SCT040 "
           f"TEMPO {ts_(3)}/{ts_(7)} 2500 BR -RA PROB40 TEMPO {ts_(8)}/{ts_(11)} 1500 TSRA")
    P = "ÖRNEK • "
    send_alert(2000, 3000, metar(2000, " BR"), taf, topic=topic, title_prefix=P)
    send_alert(2500, 1500, metar(2500), taf, topic=topic, title_prefix=P)
    send_alert(800, 800, metar(800, " FG"), taf, repeat=True, topic=topic, title_prefix=P)
    send_recovery(3500, 2500, metar(3500), taf, topic=topic, title_prefix=P)
    print("Örnek bildirimler gönderildi:", topic == ADMIN_TOPIC and "yönetici konusu" or "alarm konusu")


def main():
    mode = os.environ.get("TEST", "").strip()
    if mode in ("1", "2", "3", "4", "5"):
        run_tests(mode)
        return

    if not is_system_enabled():
        print("Sistem kapalı (SYSTEM_ENABLED=false). İşlem yapılmadı.")
        return

    data = load_all()
    st = {**default_state(), **data.get(STATE_KEY, {})}
    try:
        try:
            metar = get_metar()
        except Exception as e:
            st["fail"] += 1
            print("METAR alınamadı:", e, "| art arda başarısız:", st["fail"])
            if ADMIN_TOPIC and st["fail"] == FAIL_ALERT_COUNT:
                notify(ADMIN_TOPIC, "⚠️ SİSTEM ÇALIŞMIYOR / METAR ALINAMIYOR",
                       f"Veri kaynaklarına art arda {FAIL_ALERT_COUNT} kez ulaşılamadı.", 5, [])
            return
        st["fail"] = 0
        vis = parse_visibility(metar)
        taf = get_taf()
        print("METAR:", metar, "| görüş (m):", vis)
        print("TAF:", taf)
        handle_mgm_ihbar(st)
        if vis is None:
            print("Görüş okunamadı, METAR/TAF adımları atlanıyor.")
            return
        heartbeat(st, metar, vis)
        handle_metar(st, metar, vis, taf)
        handle_active_feed(st, metar, vis, taf)
        if taf:
            handle_taf(st, taf, vis)
    finally:
        data[STATE_KEY] = st
        save_all(data)


if __name__ == "__main__":
    main()
