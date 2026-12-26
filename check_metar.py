#!/usr/bin/env python3
"""LTCC (Diyarbakır) kötü hava (görüş) alarmı + aktif METAR/SPECI/TAF + MGM meydan ihbar takibi."""
import datetime
import html as html_lib
import json
import os
import random
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

# ===================== AYARLAR (nadiren değişir) =====================
STATION = "LTCC"
TARGET_AIRPORT = "DİYARBAKIR"
MGM_WARNING_URL = "https://hezarfen.mgm.gov.tr/UyariMeydan/Default.aspx"
MGM_XML_URL = "https://hezarfen.mgm.gov.tr/UyariMeydan/xmlGetir.ashx?dosya=MeydanUyariSistemi.xml"  # sayfanın tabloyu çektiği gerçek veri kaynağı
MGM_STATIONS = ("LTCC",)           # Hangi meydanların ihbarları izlenir (ICAO kodu)
MGM_INCLUDE_LINKED = False         # True: LTCC'ye bağlı meydanların (örn. Şanlıurfa/GAP) ihbarları da gelir; False: sadece LTCC
LEVELS = (3000, 2000, 800, 500)    # UYANDIRMA eşikleri (metre). Eşiğin kendisi de DAHİLDİR (3000 m = alarm). Eşik geçişi (aşağı VEYA yukarı) = uyandırma
MAX_REPEATS = 3                    # Onaylanmayan uyandırma bildiriminin EN FAZLA kaç kez tekrarlanacağı (ilk bildirim hariç)
ALIVE_EVERY_HOURS = 2              # "Alarm sistemi aktif" mesajı kaç saatte bir gelsin (TSİ çift saatler: 00, 02, 04 ...)
REPEAT_MIN_SECONDS = 270           # Onaylanmayan alarm bildirimi ~5 dk'da bir tekrar edilir
HEARTBEAT_HOURS_UTC = (5, 14)      # Yönetici konusuna günde 2 kez "çalışıyor" (TSİ 08:00 ve 17:00)
FAIL_ALERT_COUNT = 10              # Veri art arda bu kadar kez alınamazsa yöneticiye yüksek öncelikli uyarı
HOURLY_ALIVE_TO = "alarm"          # Saatlik "alarm sistemi aktif" mesajı: "alarm" = ortak konu (herkes görür), "admin" = sadece yönetici, "off" = kapalı
MGM_CHECK_SECONDS = 240            # MGM ihbar sayfası en sık bu aralıkla kontrol edilir (siteyi yormamak için)
CEIL_FT = 1000                     # Bulut tavanı (BKN/OVC/VV) eşiği, FEET. Eşiğin kendisi de DAHİLDİR (BKN010 = 1000 ft = alarm)
NOTIFY_ATTEMPTS = 3                # Bildirim gönderimi başarısız olursa (örn. 429) kaç kez denensin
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
NTFY_TOKEN = os.environ.get("NTFY_TOKEN", "").strip()   # isteğe bağlı: ntfy.sh hesabının erişim anahtarı
_sleep = time.sleep
_POLL_CACHE = {}
_NTFY_BLOCKED = {"v": False}      # bir çalışmada ntfy kalıcı reddederse diğer bildirimler için boşuna beklenmez


def http_get(url, timeout=20, headers=None):
    req = urllib.request.Request(url, headers={**UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        charset = r.headers.get_content_charset() or "utf-8"
    try:
        return raw.decode(charset)
    except (UnicodeDecodeError, LookupError):
        return raw.decode("cp1254", errors="replace")      # Türkçe eski sayfalar için


def _ntfy_get(url, timeout=10):
    if NTFY_TOKEN:
        return http_get(url, timeout=timeout, headers={"Authorization": f"Bearer {NTFY_TOKEN}"})
    return http_get(url, timeout=timeout)


def ACK_BTN():
    return {"action": "http", "label": "Tamam👍", "url": f"https://ntfy.sh/{ACK_TOPIC}",
            "method": "POST", "body": "tamam", "clear": True}


def notify(topic, title, message, priority=3, tags=None, actions=None, click=None):
    """True = gönderildi (ya da konu tanımsız). False = tüm denemeler başarısız oldu.
    Hata durumunda programı ÇÖKERTMEZ: 429/5xx için bekleyip yeniden dener."""
    if not topic:
        return True
    if _NTFY_BLOCKED["v"]:
        return False
    payload = {"topic": topic, "title": title,
               "message": message.encode("utf-8")[:3900].decode("utf-8", errors="ignore"),
               "priority": priority, "tags": tags or []}
    if actions:
        payload["actions"] = actions
    if click:
        payload["click"] = click
    data = json.dumps(payload).encode("utf-8")
    headers = {**UA, "Content-Type": "application/json"}
    if NTFY_TOKEN:
        headers["Authorization"] = f"Bearer {NTFY_TOKEN}"
    for attempt in range(1, NOTIFY_ATTEMPTS + 1):
        wait = 2 * attempt
        try:
            req = urllib.request.Request("https://ntfy.sh/", data=data, headers=headers, method="POST")
            urllib.request.urlopen(req, timeout=20).read()
            for k in [k for k in _POLL_CACHE if k[0] == topic]:
                del _POLL_CACHE[k]
            return True
        except urllib.error.HTTPError as e:
            print(f"ntfy hatası {e.code} (deneme {attempt}/{NOTIFY_ATTEMPTS})")
            if e.code not in (429, 500, 502, 503, 504):
                return False
            ra = ((e.headers.get("Retry-After") if e.headers else "") or "").strip()
            if ra.isdigit():
                wait = min(int(ra), 15)
        except Exception as e:
            print(f"ntfy gönderim hatası: {e} (deneme {attempt}/{NOTIFY_ATTEMPTS})")
        if attempt < NOTIFY_ATTEMPTS:
            _sleep(wait + random.random())
    _NTFY_BLOCKED["v"] = True                               # bu çalışmanın geri kalanında tekrar deneme
    return False


def check_ack(since_epoch):
    """Biri 'Tamam👍'a bastı mı? (basılınca ack konusuna mesaj düşer)"""
    try:
        txt = _ntfy_get(f"https://ntfy.sh/{ACK_TOPIC}/json?poll=1&since={since_epoch}")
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
    (İki çalışma üst üste binse ya da durum dosyası eski kalsa bile çift bildirimi engeller.)
    Aynı çalışmada aynı konuya yapılan sorgular önbelleğe alınır (istek sayısını azaltır)."""
    if not topic or not needle:
        return False
    key = (topic, window)
    txt = _POLL_CACHE.get(key)
    if txt is None:
        try:
            txt = _ntfy_get(f"https://ntfy.sh/{topic}/json?poll=1&since={int(time.time()) - window}")
        except Exception as e:
            print("Çift bildirim kontrolü yapılamadı:", e)
            return False
        _POLL_CACHE[key] = txt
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
REPORT_TYPE = {}


def report_type(metar):
    """'METAR' ya da 'SPECI'. Kaynak belirtmediyse: LTCC rutin raporları :20 ve :50'de yayınlanır, diğerleri SPECI."""
    obs = metar.split()[1]
    t = REPORT_TYPE.get(obs)
    if t:
        return t
    m = re.fullmatch(r"\d{4}(\d{2})Z", obs)
    return "METAR" if m and m.group(1) in ("20", "50") else "SPECI"


def get_metar():
    """İki kaynaktan okur, TAF satırlarını eler, EN YENİ gözlemi (METAR/SPECI) döndürür."""
    now = utcnow()
    reports = []
    try:
        txt = http_get(f"https://aviationweather.gov/api/data/metar?ids={STATION}&format=raw&hours=3")
        reports += [(m[1] or "", m[2]) for m in re.finditer(rf"(?:\b(METAR|SPECI)\s+)?({STATION} \d{{6}}Z[^\n]*)", txt)]
    except Exception as e:
        print("Resmi METAR kaynağı hatası:", e)
    try:
        html = http_get(f"https://tr.allmetsat.com/metar-taf/turkiye.php?icao={STATION}")
        reports += [(m[1] or "", m[2]) for m in re.finditer(rf"(?:\b(METAR|SPECI)\s+)?({STATION} \d{{6}}Z[^\n<]*)", html)]
    except Exception as e:
        print("Yedek METAR kaynağı hatası:", e)
    best, best_t = None, None
    for typ, r in reports:
        r = r.strip()
        parts = r.split()
        if len(parts) > 2 and re.fullmatch(r"\d{4}/\d{4}", parts[2]):
            continue                                    # bu bir TAF
        t = _obs_key(r, now)
        if t is None or t > now + datetime.timedelta(hours=1):
            continue
        if typ:
            REPORT_TYPE[parts[1]] = typ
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


def _bool(v):
    return (v or "").strip().lower() == "true"


def _parse_mgm_period(text):
    """'202612110330-202612112400' (UTC) -> (başlangıç, bitiş). 2400 = ertesi gün 00:00."""
    m = re.fullmatch(r"\s*(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})\s*-\s*(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})\s*", text or "")
    if not m:
        return None, None
    g = [int(x) for x in m.groups()]
    start = datetime.datetime(g[0], g[1], g[2], tzinfo=UTC) + datetime.timedelta(hours=g[3], minutes=g[4])
    end = datetime.datetime(g[5], g[6], g[7], tzinfo=UTC) + datetime.timedelta(hours=g[8], minutes=g[9])
    return start, end


def _parse_mgm_issue(text):
    m = re.fullmatch(r"\s*(\d{2})/(\d{2})/(\d{4})\s+(\d{2}):(\d{2})\s*", text or "")
    if not m:
        return None
    return datetime.datetime(int(m[3]), int(m[2]), int(m[1]), int(m[4]), int(m[5]), tzinfo=UTC)


def get_mgm_warnings():
    """MGM Meydan Uyarı XML'ini okur. Dönen: (izlenen meydanlara ait ihbarlar, XML'deki toplam ihbar sayısı)."""
    xml = http_get(MGM_XML_URL, timeout=15).lstrip("\ufeff")
    xml = re.sub(r"^\s*<\?xml[^>]*\?>", "", xml)
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as e:
        raise RuntimeError(f"XML okunamadı: {e}")
    items = root.findall("Uyari")
    if not items:
        raise RuntimeError("XML'de hiç ihbar bulunamadı")
    codes = {c.upper() for c in MGM_STATIONS}
    target = _norm(TARGET_AIRPORT)
    out = []
    for u in items:
        t = lambda tag: (u.findtext(tag) or "").strip()
        ust, alt = t("UstMeydan"), t("AltMeydan")
        ust_ind, alt_ind = t("UstMeydanIndikator").upper(), t("AltMeydanIndikator").upper()
        own = alt_ind in codes or (not alt_ind and _norm(alt) == target)          # ihbar bu meydanın kendisi için
        linked = ust_ind in codes or (not ust_ind and bool(ust) and _norm(ust) == target)   # bu meydana bağlı meydan için
        if not (own or (MGM_INCLUDE_LINKED and linked)):
            continue
        start, end = _parse_mgm_period(t("GecerlilikPeriyodu"))
        uid = t("Id")
        iptal, guncelleme = _bool(t("Iptal")), _bool(t("Guncelleme"))
        out.append({
            "key": f"{uid}|{'I' if iptal else '-'}|{'G' if guncelleme else '-'}|{t('GuncellemeZamani')}",
            "id": uid,
            "url": urllib.parse.urljoin(MGM_WARNING_URL, f"FrmUyariTek.aspx?id={uid}") if uid else None,
            "meydan": alt or ust, "kod": alt_ind or ust_ind,
            "bagli": ust if alt else "", "bagli_kod": ust_ind if alt else "",
            "yayin": _parse_mgm_issue(t("IhbarZamani")), "yayin_ham": t("IhbarZamani"),
            "start": start, "end": end, "periyot_ham": t("GecerlilikPeriyodu"),
            "no": t("IhbarNo"), "hadise": t("MeteorolojikHadise"),
            "gozlem": _bool(t("Gozlem")), "tahmin": _bool(t("Tahmin")),
            "aciklama": re.sub(r"\s+", " ", t("Aciklama")), "hazirlayan": t("Hazirlayan"),
            "iptal": iptal, "guncelleme": guncelleme,
        })
    return out, len(items)


def mgm_period_text(w):
    if w["start"] and w["end"]:
        return f"{tr_str(w['start'])} – {tr_str(w['end'])}"
    return w["periyot_ham"] or "belirtilmemiş"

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


# --- RVR (pist görüş mesafesi): R34/0350D, R16/0350N, R24L/0950V1100U, R16/P2000, R16/M0050, R16////// (ölçülemiyor)
RVR_RE = re.compile(r"R(\d{2}[LCR]?)/([PM]?)(\d{4})(?:V([PM]?)(\d{4}))?([UDN]?)")
RVR_NA_RE = re.compile(r"R(\d{2}[LCR]?)/+")
RVR_TREND_TR = {"U": "artıyor", "D": "azalıyor", "N": "değişmiyor"}


def parse_rvr(tokens):
    out = []
    for tok in tokens:
        if tok in ("RMK", "NOSIG", "TEMPO", "BECMG"):
            break
        m = RVR_RE.fullmatch(tok)
        if m:
            lo = int(m[3])
            hi = int(m[5]) if m[5] else None
            out.append({"rwy": m[1], "prefix": m[2], "lo": lo, "hi": hi, "trend": m[6],
                        "val": lo if m[2] != "P" else None})      # 'P' (şundan fazla) değeri sınırlayıcı sayılmaz
            continue
        m = RVR_NA_RE.fullmatch(tok)
        if m:
            out.append({"rwy": m[1], "prefix": "", "lo": None, "hi": None, "trend": "", "val": None, "na": True})
    return out


# --- Bulut: FEW/SCT/BKN/OVC + yükseklik (yüzlerce feet), VV = dikey görüş. TAVAN = en alçak BKN, OVC ya da VV.
CLOUD_RE = re.compile(r"(FEW|SCT|BKN|OVC)(\d{3})(CB|TCU)?")
VV_RE = re.compile(r"VV(\d{3})")
COVER_TR = {"BKN": "parçalı", "OVC": "kapalı", "VV": "dikey görüş"}


def parse_clouds(tokens):
    layers, vv = [], None
    for tok in tokens:
        if tok in ("RMK", "NOSIG", "TEMPO", "BECMG"):
            break
        m = CLOUD_RE.fullmatch(tok)
        if m:
            layers.append({"cover": m[1], "ft": int(m[2]) * 100, "tok": tok})
            continue
        m = VV_RE.fullmatch(tok)
        if m:
            vv = {"cover": "VV", "ft": int(m[1]) * 100, "tok": tok}
    cands = [l for l in layers if l["cover"] in ("BKN", "OVC")] + ([vv] if vv else [])
    ceil = min(cands, key=lambda l: l["ft"]) if cands else None
    return layers, ceil


def parse_obs(metar):
    """Görüş + RVR + bulut tavanı. 'eff' = alarmda kullanılan ESAS görüş değeri (görüş ve en düşük RVR'den küçük olan)."""
    toks = metar.split()[2:]
    vis = vis_from_tokens(toks)
    rvr = parse_rvr(toks)
    vals = [r["val"] for r in rvr if r["val"] is not None]
    rvr_min = min(vals) if vals else None
    eff, src = vis, "vis"
    if vis is not None and rvr_min is not None and rvr_min < vis:
        eff, src = rvr_min, "rvr"
    layers, ceil = parse_clouds(toks)
    return {"vis": vis, "rvr": rvr, "rvr_min": rvr_min, "eff": eff, "src": src,
            "clouds": layers, "ceil_ft": ceil["ft"] if ceil else None,
            "ceil_tok": ceil["tok"] if ceil else "", "ceil_cover": ceil["cover"] if ceil else ""}


def ceil_is_low(info):
    return info["ceil_ft"] is not None and info["ceil_ft"] <= CEIL_FT


def cloud_lines(info, only_low=False):
    c = info["ceil_ft"]
    if c is None:
        return []
    low = c <= CEIL_FT
    if only_low and not low:
        return []
    return [f"TAVAN: {info['ceil_tok']} ({c} ft, {COVER_TR.get(info['ceil_cover'], '')})"
            + (f" ⚠️ {CEIL_FT} ft ve altı" if low else "")]


def rvr_lines(info):
    if not info["rvr"]:
        return []
    parts = []
    for r in info["rvr"]:
        if r.get("na"):
            parts.append(f"R{r['rwy']} ölçülemiyor")
            continue
        if r["hi"] is not None:
            v = f"{r['lo']}–{r['hi']}"
        elif r["prefix"] == "M":
            v = f"<{r['lo']}"
        elif r["prefix"] == "P":
            v = f">{r['lo']}"
        else:
            v = f"{r['lo']}"
        tr = RVR_TREND_TR.get(r["trend"], "")
        parts.append(f"R{r['rwy']} {v} m" + (f" ({tr})" if tr else ""))
    return ["RVR: " + " • ".join(parts)]


def rvr_suffix(metar, vis):
    info = parse_obs(metar)
    return " (RVR)" if info["src"] == "rvr" and info["eff"] == vis else ""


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
# MAKRO ANAHTAR KELİMELERİ: bu ifadeler SADECE uyandırma gerektiren olaylarda bildirim başlığında geçer.
WAKE_WORD = {"down": "GÖRÜŞ DÜŞTÜ", "up": "GÖRÜŞ YÜKSELDİ", "recovered": "GÖRÜŞ DÜZELDİ"}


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


def crossed_levels(prev, vis):
    """Önceki ve şimdiki görüş arasında geçilen eşikler (eşiğin kendisi 'altında' sayılır)."""
    if prev is None:
        return []
    if vis < prev:
        return [t for t in LEVELS if vis <= t < prev]
    if vis > prev:
        return [t for t in LEVELS if prev <= t < vis]
    return []


def build_body(vis, prev, metar, taf, now, extra=None):
    d = dir_of(vis, prev)
    lines = []
    if extra:
        lines += [extra, ""]
    bl = band_line(vis)
    if bl:
        lines.append(bl)
    arrow_part = f"{ARROW[d]}" + (f" (önceki: {prev} m)" if prev is not None else "")
    info = parse_obs(metar)
    if info["rvr"]:
        lines.append(f"GÖRÜŞ: {info['vis']} m")
        lines += rvr_lines(info)
        lines.append(f"ESAS DEĞER: {vis} m ({'RVR' if info['src'] == 'rvr' else 'görüş'}) {arrow_part}")
    else:
        lines.append(f"GÖRÜŞ: {vis} m {arrow_part}")
    lines += cloud_lines(info)
    obs_dt = _obs_key(metar, now)
    lines += ["", f"METAR/SPECI (TSİ {(obs_dt + TR_OFFSET).strftime('%H.%M')}):" if obs_dt else "METAR/SPECI:",
              metar, ""]
    lines += taf_block(taf, now)
    return "\n".join(lines)


CEIL_WORD = {"down": "TAVAN DÜŞTÜ", "up": "TAVAN DÜZELDİ"}


def send_wake(kind, vis, prev, metar, taf, repeat=False, topic=None, title_prefix="", ceil_kind=None):
    """UYANDIRMA bildirimi. kind: 'down' / 'up' / 'recovered' (görüş eşik geçişi) ve/veya ceil_kind: 'down' / 'up'
    (bulut tavanı 1000 ft eşiği geçişi). Başlıktaki anahtar kelimeler makroyu tetikler."""
    now = utcnow()
    info = parse_obs(metar)
    if kind is None and ceil_kind is None:
        kind = "down"
    parts, extras = [], []
    if kind:
        arrow = ARROW["down" if kind == "down" else "up"]
        parts.append(f"{arrow} {STATION} {WAKE_WORD[kind]}: {vis} m{rvr_suffix(metar, vis)}")
        crossed = crossed_levels(prev, vis)
        if kind == "recovered":
            extras.append(f"Görüş {TOP} m'nin üstüne çıktı. Bundan sonra {TOP} m üstündeki küçük değişiklikler "
                          f"bildirilmez; tekrar {TOP} m ve altına inerse haber verilir.")
        elif crossed:
            extras.append(("Aşağı" if kind == "down" else "Yukarı") + " yönlü eşik geçişi: "
                          + ", ".join(f"{t} m" for t in crossed))
    if ceil_kind:
        c_arrow = ARROW["down" if ceil_kind == "down" else "up"]
        ctext = (f"{info['ceil_tok']} ({info['ceil_ft']} ft)" if info["ceil_ft"] is not None else "bulut tavanı yok")
        parts.append(("" if kind else f"{c_arrow} {STATION} ") + f"{CEIL_WORD[ceil_kind]}: {ctext}")
        extras.append(f"Bulut tavanı eşiği: {CEIL_FT} ft ({'aşağı' if ceil_kind == 'down' else 'yukarı'} yönlü geçiş; BKN/OVC/VV, eşik dahil)")
    title = title_prefix + " • ".join(parts)
    body = build_body(vis, prev, metar, taf, now, extra="\n".join(extras) or None)
    if repeat:
        title = f"⚠️ GÖRMEMİŞ OLABİLİRSİNİZ — {title}"
        body = "Bu uyarı henüz onaylanmadı. Tamam👍 butonuna basılınca tekrarlar durur.\n\n" + body
    return notify(topic or ALARM_TOPIC, title, body, 5, [], [ACK_BTN()])


def send_update(vis, prev, metar, taf, topic=None, title_prefix=""):
    """Eşik geçişi OLMAYAN ama kötü hava sürüyor (görüş ≤ 3000 m ve/veya tavan ≤ 1000 ft): sadece bilgi. Anahtar kelime YOK."""
    now = utcnow()
    info = parse_obs(metar)
    d = dir_of(vis, prev)
    word = {"down": "azaldı", "up": "arttı", "same": "aynı", "none": "güncel"}[d]
    csfx = f" • tavan {info['ceil_tok']} ({info['ceil_ft']} ft)" if ceil_is_low(info) else ""
    title = f"{title_prefix}{ARROW[d]} {STATION} görüş güncellemesi: {vis} m{rvr_suffix(metar, vis)} ({word}){csfx}"
    body = build_body(vis, prev, metar, taf, now, extra="Eşik geçişi yok: sadece bilgi.")
    return notify(topic or ALARM_TOPIC, title, body, 4, [])


# ----------------------------------------------------------------- durum dosyası
def default_state():
    return {"level": 0, "acked": False, "alert_start": 0, "last_sent": 0, "alert_prev": None,
            "last_obs": "", "last_vis": None, "taf_keys": [], "hb_done": [], "fail": 0,
            "feed_obs": "", "feed_taf": "", "mgm_seen": [], "hourly_ok": "", "mgm_last": 0, "mgm_fail": 0,
            "repeats": 0, "wake_pending": False, "wake_kind": "", "last_metar": "",
            "last_ceil": None, "wake_ceil": "", "feed_vis": None}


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
def maybe_send_alive(st, vis):
    """Kötü hava yokken, her ALIVE_EVERY_HOURS saatte bir 'alarm sistemi aktif' mesajı."""
    now = utcnow()
    local = now + TR_OFFSET
    slot = f"{local.strftime('%Y-%m-%d')}-{local.hour // ALIVE_EVERY_HOURS * ALIVE_EVERY_HOURS:02d}"
    latest_st = {**default_state(), **load_all().get(STATE_KEY, {})}
    if st.get("hourly_ok") == slot or latest_st.get("hourly_ok") == slot:
        return
    st["hourly_ok"] = slot
    all_data = load_all()                                # önce kaydet: iki çalışma üst üste binse çift mesaj çıkmasın
    all_data[STATE_KEY] = st
    save_all(all_data)
    alive_topic = {"alarm": ALARM_TOPIC, "admin": ADMIN_TOPIC}.get(HOURLY_ALIVE_TO, "")
    alive_mark = f"Kontrol saati: {slot}"
    if not already_sent(alive_topic, alive_mark, window=3 * 3600):
        notify(alive_topic, f"🛡️ {STATION} Alarm Sistemi Aktif",
               f"Alarm sistemi aktif. Şu anki görüş: {vis} m; {TOP} m ve altına düşerse bilgi verilecek.\n{alive_mark}",
               2, [])


def handle_metar(st, metar, vis, taf):
    """Mantık: görüş eşik bantları arasında YER DEĞİŞTİRİRSE (aşağı ya da yukarı) ya da bulut tavanı 1000 ft eşiğini
    geçerse UYANDIRMA bildirimi; kötü hava sürerken eşik geçişi olmayan raporlar sadece BİLGİ; kötü hava yoksa sessiz."""
    now = utcnow()
    obs = metar.split()[1]
    if st["last_obs"]:
        last_dt, obs_dt = _obs_key(st["last_obs"], now), _obs_key(obs, now)
        if last_dt and obs_dt and obs_dt < last_dt:
            print("Eski/bayat rapor yoksayıldı:", obs, "(son işlenen:", st["last_obs"], ")")
            return
    new_report = obs != st["last_obs"]
    prev = st["last_vis"]
    lvl = level_of(vis)
    old = level_of(prev) if prev is not None else 0
    info = parse_obs(metar)
    ceil_low = ceil_is_low(info)
    last_ceil = st.get("last_ceil")
    old_low = last_ceil is not None and last_ceil <= CEIL_FT
    now_ts = int(time.time())

    if new_report:
        kind = None
        if lvl > old:
            kind = "down"
        elif lvl < old:
            kind = "recovered" if lvl == 0 else "up"
        ceil_kind = "down" if (ceil_low and not old_low) else "up" if (old_low and not ceil_low) else None
        if kind or ceil_kind:                             # UYANDIRMA olayı
            ok = True
            if not already_sent(ALARM_TOPIC, metar, title_not="GÖRMEMİŞ"):
                ok = send_wake(kind, vis, prev, metar, taf, ceil_kind=ceil_kind)
            if ok is False:
                print("Uyandırma bildirimi gönderilemedi, bir sonraki çalışmada tekrar denenecek.")
                return                                    # durum güncellenmez: aynı rapor yeniden işlenir
            st.update(acked=False, alert_start=now_ts, last_sent=now_ts, alert_prev=prev, repeats=0,
                      wake_pending=True, wake_kind=kind or "", wake_ceil=ceil_kind or "")
        elif lvl > 0 or ceil_low:                         # kötü hava sürüyor ama eşik geçişi yok: sadece bilgi
            ok = True
            if not already_sent(ALARM_TOPIC, metar, title_has="güncellemesi"):
                ok = send_update(vis, prev, metar, taf)
            if ok is False:
                print("Bilgi bildirimi gönderilemedi, bir sonraki çalışmada tekrar denenecek.")
                return
            st["wake_pending"] = False
    elif st["wake_pending"] and not st["acked"] and st["repeats"] < MAX_REPEATS:
        if check_ack(st["alert_start"]):                  # biri Tamam👍'a bastı
            st.update(acked=True, wake_pending=False)
        elif time.time() - st["last_sent"] >= REPEAT_MIN_SECONDS:
            ok = send_wake(st["wake_kind"] or None, vis, st["alert_prev"], metar, taf, repeat=True,
                           ceil_kind=st.get("wake_ceil") or None)
            if ok is not False:
                st.update(last_sent=int(time.time()), repeats=st["repeats"] + 1)

    st["level"] = lvl
    st.update(last_obs=obs, last_vis=vis, last_ceil=info["ceil_ft"])
    if lvl == 0 and not ceil_low:
        maybe_send_alive(st, vis)


def handle_taf(st, taf, cur_vis):
    """TAF'ta görüşü eşik altına düşüren YENİ bir beklenti çıkarsa tek seferlik haber ver."""
    now = utcnow()
    items = taf_items(taf, now)
    new = [a for a in items if a["low"] and a["key"] not in st["taf_keys"]]
    if not new:
        return
    low = min(a["vis"] for a in new)
    taf_mark = f"TAF yayını: {(taf.split() + ['', ''])[1]}"
    lines = [f"Şu anda anlık görüş: {cur_vis} m" if cur_vis is not None else "", "",
             "TAF beklentisi (TSİ):"] + [a["line"] for a in items] + ["", taf_mark]
    ok = True
    if not already_sent(ALARM_TOPIC, taf_mark, title_has="TAF:"):
        ok = notify(ALARM_TOPIC, f"🔮 {STATION} TAF: görüş {low} m bekleniyor", "\n".join(lines).strip(), 4, [])
    if ok is False:
        return
    st["taf_keys"] = (st["taf_keys"] + [a["key"] for a in new])[-60:]


def handle_active_feed(st, metar, vis, taf):
    """Aktif akış: yeni METAR/SPECI ve/veya yeni TAF'ı, NEYİN değiştiğini belirterek FEED_TOPIC'e gönderir."""
    if not FEED_TOPIC:
        return
    now = utcnow()
    obs = metar.split()[1]
    taf_norm = " ".join((taf or "").split())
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
    info = parse_obs(metar)
    rtype = report_type(metar)
    taf_time = (taf_id.split() + ["", ""])[1] or "-"
    labels, head = [], []
    if new_obs:
        labels.append(f"yeni {rtype}")
        head.append(f"🆕 Yeni {rtype} yayınlandı (TSİ {obs_str})")
    if new_taf:
        labels.append("yeni TAF")
        head.append(f"🔄 Yeni TAF yayınlandı (TAF {taf_time})")
    prev_vis = st.get("feed_vis")
    vis_line = f"GÖRÜŞ: {vis} m"
    if new_obs and prev_vis is not None and vis != prev_vis:
        vis_line += f" {ARROW[dir_of(vis, prev_vis)]} (önceki: {prev_vis} m)"
    lines = head + ["", vis_line, *rvr_lines(info), *cloud_lines(info, only_low=True), "",
                    *taf_block(taf, now), "",
                    f"METAR/SPECI (TSİ {obs_str}):" if obs_dt else "METAR/SPECI:", metar]
    rvr_sfx = f" • RVR {info['rvr_min']} m" if info["rvr_min"] is not None else ""
    csfx = f" • tavan {info['ceil_ft']} ft" if ceil_is_low(info) else ""
    title = f"📡 {STATION} {' + '.join(labels)}: {vis} m{rvr_sfx}{csfx}"
    feed_mark = f"Kaynak: {obs} • TAF {taf_time}"
    lines += ["", feed_mark]
    ok = True
    if not already_sent(FEED_TOPIC, feed_mark):
        ok = notify(FEED_TOPIC, title, "\n".join(lines).strip(), 3, [])
    if ok is False:
        return                                          # durum güncellenmez, sonraki çalışmada tekrar denenir
    if new_obs:
        st["feed_obs"] = obs
        st["feed_vis"] = vis
    if new_taf:
        st["feed_taf"] = taf_id


def handle_mgm_ihbar(st):
    """İzlenen meydanlara yeni ihbar / güncelleme / iptal gelince FEED_TOPIC'e tek seferlik bildirir."""
    if not FEED_TOPIC:
        return
    if time.time() - st.get("mgm_last", 0) < MGM_CHECK_SECONDS:
        return
    st["mgm_last"] = int(time.time())
    try:
        warnings, total = get_mgm_warnings()
        st["mgm_fail"] = 0
        print(f"MGM ihbar verisi okundu: toplam {total} ihbar, izlenen meydanlar: {len(warnings)}")
    except Exception as e:
        st["mgm_fail"] = st.get("mgm_fail", 0) + 1
        print("MGM meydan uyarı kontrol hatası:", e, "| art arda:", st["mgm_fail"])
        if ADMIN_TOPIC and st["mgm_fail"] == MGM_FAIL_ALERT:
            notify(ADMIN_TOPIC, "⚠️ MGM ihbar verisi okunamıyor",
                   f"Art arda {MGM_FAIL_ALERT} kez okunamadı: {e}", 3, [])
        return

    seen = st.get("mgm_seen", [])
    now = utcnow()
    fresh = [w for w in warnings
             if w["key"] not in seen
             and not (w["end"] is not None and w["end"] < now - datetime.timedelta(hours=1))]   # süresi çoktan bitmiş eski kayıtlar

    done = []
    for w in fresh:
        tag = "İPTAL" if w["iptal"] else "GÜNCELLEME" if w["guncelleme"] else "YENİ"
        hadise = w["hadise"] or "Belirtilmemiş"
        tur = ", ".join(x for x, f in (("Gözlem", w["gozlem"]), ("Tahmin", w["tahmin"])) if f)
        lines = [f"Meteorolojik ihbar ({tag})",
                 f"Meydan: {w['meydan']}" + (f" ({w['kod']})" if w["kod"] else "")]
        if w["bagli"]:
            lines.append(f"Bağlı olduğu meydan: {w['bagli']}" + (f" ({w['bagli_kod']})" if w["bagli_kod"] else ""))
        lines += [f"Hadise: {hadise}"]
        if tur:
            lines.append(f"Tür: {tur}")
        lines += [f"Geçerlilik (TSİ): {mgm_period_text(w)}",
                  f"Yayın (TSİ): {tr_str(w['yayin']) if w['yayin'] else w['yayin_ham']}",
                  f"Uyarı No: {w['no']}",
                  f"Açıklama: {w['aciklama'] or 'belirtilmemiş'}"]
        if w["hazirlayan"]:
            lines.append(f"Hazırlayan: {w['hazirlayan']}")
        mgm_mark = f"Kayıt: {w['key']}"
        lines += ["", mgm_mark]
        ok = True
        if not already_sent(FEED_TOPIC, mgm_mark, window=6 * 3600):
            ok = notify(FEED_TOPIC, f"🚨 {w['meydan']} MGM İHBAR ({tag}): {hadise}", "\n".join(lines), 4, [], click=w["url"])
        if ok is not False:
            done.append(w["key"])
    if done:
        st["mgm_seen"] = (seen + done)[-80:]


def heartbeat(st, metar, vis):
    """Sadece yönetici konusuna, günde 2 kez 'sistem çalışıyor'."""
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
    ok = True
    if not already_sent(ADMIN_TOPIC, mark, window=6 * 3600):
        ok = notify(ADMIN_TOPIC, "✅ Sistem çalışıyor",
                    f"{STATION} görüş alarmı aktif (eşik {TOP} m).\nSon görüş: {vis} m, seviye: {level_of(vis)}.\n{metar}\n{mark}",
                    2, [])
    if ok is not False:
        st["hb_done"] = (st["hb_done"] + [x for x in (f"{today}-{h}" for h in due) if x not in st["hb_done"]])[-6:]


def run_mgm_diagnostic():
    """TEST=3: MGM ihbar verisini okur, sonucu yönetici konusuna yazar."""
    topic = ADMIN_TOPIC or ALARM_TOPIC
    try:
        warnings, total = get_mgm_warnings()
    except Exception as e:
        notify(topic, "🔎 MGM teşhis: OKUNAMADI ❌", f"Hata: {e}", 3, [])
        print("MGM okunamadı:", e)
        return
    now = utcnow()
    lines = [f"XML okundu ✅ Toplam {total} ihbar, izlenen meydanlar ({', '.join(MGM_STATIONS)}"
             f"{' + bağlılar' if MGM_INCLUDE_LINKED else ''}): {len(warnings)}"]
    if not warnings:
        lines.append("Şu an bu meydanlar için kayıtlı ihbar yok. Veri doğru okunuyor, yeni ihbar gelince bildirilecek.")
    for w in warnings[:5]:
        durum = "İPTAL" if w["iptal"] else "GÜNCELLEME" if w["guncelleme"] else "yeni/geçerli"
        gecmis = " (süresi dolmuş: bildirilmez)" if w["end"] and w["end"] < now - datetime.timedelta(hours=1) else ""
        lines.append(f"• {w['meydan']} ({w['kod']}) No {w['no']} | {w['hadise']} | {mgm_period_text(w)} | {durum}{gecmis}")
    notify(topic, "🔎 MGM teşhis: OKUNDU ✅", "\n".join(lines), 3, [])
    print("MGM teşhis gönderildi:", len(warnings), "ihbar")


def run_tests(mode):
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
    send_wake("down", 2800, 4000, metar(2800, " BR"), taf, topic=topic, title_prefix=P)      # 3000 m eşiği geçildi
    send_update(1100, 1200, metar(1100, " BCFG"), taf, topic=topic, title_prefix=P)           # aynı bant: uyandırmaz
    send_wake("down", 600, 4000, metar(4000, " R34/0600D R16////// BCFG"), taf, topic=topic, title_prefix=P)   # görüş 4000 ama RVR 600: esas değer RVR
    send_wake("up", 2100, 700, metar(2100), taf, topic=topic, title_prefix=P)                 # yukarı yönlü: 800 ve 2000 geçildi
    send_wake("down", 700, 1100, metar(700, " FG"), taf, repeat=True, topic=topic, title_prefix=P)   # 'görmemiş olabilirsiniz' tekrarı
    send_wake("recovered", 3500, 2100, metar(3500), taf, topic=topic, title_prefix=P)         # 3000 m üstüne çıktı
    metar_c = lambda v, cl: f"{STATION} {tok(t0)} 23004KT {v} {cl} 08/05 Q1009 NOSIG"
    send_wake(None, 9999, 9999, metar_c(9999, "FEW005 BKN004"), taf, topic=topic, title_prefix=P, ceil_kind="down")   # sadece tavan düştü
    send_wake("down", 700, 2500, metar_c(700, "VV003"), taf, topic=topic, title_prefix=P, ceil_kind="down")           # görüş + tavan birlikte
    send_wake(None, 9999, 9999, metar_c(9999, "BKN020"), taf, topic=topic, title_prefix=P, ceil_kind="up")            # tavan düzeldi
    print("Örnek bildirimler gönderildi:", topic == ADMIN_TOPIC and "yönetici konusu" or "alarm konusu")


def main():
    _NTFY_BLOCKED["v"] = False
    mode = os.environ.get("TEST", "").strip()
    if mode in ("1", "2", "3"):
        run_tests(mode)
        return

    if not is_system_enabled():
        print("Sistem kapalı (SYSTEM_ENABLED=false). İşlem yapılmadı.")
        return

    _POLL_CACHE.clear()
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
        now_ = utcnow()
        last_metar = st.get("last_metar", "")
        if last_metar and last_metar != metar:             # kaynak eski bir rapor döndürdüyse bilinen en yeniyi kullan
            a_, b_ = _obs_key(last_metar, now_), _obs_key(metar, now_)
            if a_ and b_ and b_ < a_:
                print("Kaynak eski rapor döndürdü, bilinen en yeni rapor kullanılıyor:", metar.split()[1], "->", last_metar.split()[1])
                metar = last_metar
        st["last_metar"] = metar
        info = parse_obs(metar)
        vis, eff = info["vis"], info["eff"]
        taf = get_taf()
        print("METAR:", metar, "| görüş (m):", vis, "| en düşük RVR:", info["rvr_min"], "| esas değer:", eff)
        print("TAF:", taf)
        handle_mgm_ihbar(st)
        if vis is None:
            print("Görüş okunamadı, METAR/TAF adımları atlanıyor.")
            return
        heartbeat(st, metar, eff)
        handle_metar(st, metar, eff, taf)
        handle_active_feed(st, metar, vis, taf)
        if taf:
            handle_taf(st, taf, vis)
    finally:
        data[STATE_KEY] = st
        save_all(data)


if __name__ == "__main__":
    main()
