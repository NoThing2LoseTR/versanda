"""Metin çevirisi: Google (ücretsiz, anahtarsız), yedeği Microsoft (anahtarsız), DeepL (anahtar ile) ya da Ollama
(yerel); internet yoksa bilgisayardaki model (bkz. yerel_ceviri)."""
from __future__ import annotations

import concurrent.futures
import email.utils
import http.client
import json
import logging
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, OrderedDict
from pathlib import Path

from . import langs, sozluk
from .yerel_ceviri import (
    STATE_DOWNLOADING,
    STATE_ERROR,
    STATE_LOADING,
    LocalTranslator,
    split_sentences,
)

log = logging.getLogger(__name__)

GOOGLE_HOST = "translate.googleapis.com"
GOOGLE_PATH = "/translate_a/single"
GOOGLE_URL = f"https://{GOOGLE_HOST}{GOOGLE_PATH}"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
# Yedek çevrim içi hizmet: Microsoft Edge tarayıcısının sayfa çevirisinin kullandığı adres. Anahtar ya da
# belirteç istemez; gövde düz yazı DİZİSİdir, yanıt aynı sırada gelir. Belgelenmemiş bir adrestir: Microsoft bir gün
# değiştirebilir (eski "translate/auth" belirteçli yolu 2026 yazında kapattı). O zaman program çevrim dışı modele
# düşer; kalıcı çare, Azure Translator'ın ücretsiz anahtarıdır (ayda 2 milyon harf).
MS_HOST = "edge.microsoft.com"
MS_PATH = "/translate/translatetext"
MS_URL = f"https://{MS_HOST}{MS_PATH}"
BACKUP_ENGINE = "microsoft"
ENGINE_NAMES = {"google": "Google", "microsoft": "Microsoft", "deepl": "DeepL", "ollama": "Ollama"}
CACHE_SIZE = 6000
CACHE_FILE = "ceviri_onbellek.json"
SAMPLE_TEXTS = 300     # performans raporu için örnek olarak tutulan son ekran yazıları
SAMPLE_CHARS = 220


class TranslationError(Exception):
    pass


class RateLimited(TranslationError):
    """Google isteği geri çevirdi: bu bağlantıdan (IP adresinden) kısa sürede çok fazla istek gitmiş (HTTP 429).
    İnternet çalışıyordur; sorun bağlantıda değil, Google'ın ücretsiz adresinin koyduğu sınırdadır.
    retry_after: Google'ın önerdiği bekleme (sn) ya da None (söylemediyse).
    sent: istek Google'a gitti mi (False: sınır sürdüğü için hiç gönderilmedi, bkz. Translator._limit_gate)."""

    def __init__(self, message: str, retry_after: float | None = None, sent: bool = True):
        super().__init__(message)
        self.retry_after = retry_after
        self.sent = sent


def parse_retry_after(value, now: float | None = None) -> float | None:
    """"Retry-After" başlığı: saniye sayısı ya da tarih. Kaç saniye beklenmesi istendiğini verir (anlaşılmazsa
    None)."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    return max(0.0, when.timestamp() - (time.time() if now is None else now))


def _header(source, name: str) -> str | None:
    """Yanıtın (ya da başlık sözlüğünün) `name` başlığı; yoksa None."""
    for attr in ("getheader", "get"):
        getter = getattr(source, attr, None)
        if callable(getter):
            try:
                return getter(name)
            except (TypeError, KeyError, ValueError):
                return None
    return None


def is_rate_limit(status: int, location: str | None = None) -> bool:
    """Google'ın "çok fazla istek" yanıtı mı: HTTP 429 ya da "olağan dışı trafik" sayfasına (…/sorry/…) yönlendirme."""
    if status == 429:
        return True
    return status in (301, 302, 303, 307, 308) and "/sorry" in str(location or "")


class WarmPool:
    """Google'a açık duran (sıcak) HTTPS bağlantıları. En son kullanılan en üsttedir; istek onu alır.

    Neden: her iş parçacığı KENDİ bağlantısını kullansa, çeviriler önbellekten geldikçe Google'a seyrek gidildiği için
    sıra hep hiç açılmamış ya da çoktan kapanmış bir bağlantıya gelir: yeniden el sıkışma (Windows'ta sertifika
    deposunun her bağlantıda yeniden okunmasıyla birlikte) 0,3-0,9 sn sürer.

    Bağlantılar bu yüzden ortak: istek en son kullanılanı (en sıcak olanı) alır, yinelenen istek bir sonrakini.
    Sertifika bağlamı bir kez kurulur. Uzun süre boşta kalmış bağlantıya güvenilmez (sunucu kapatmış olabilir):
    kapatılıp yenisi açılır; canlı çeviri açıkken üsttekiler küçük isteklerle sıcak tutulur (bkz.
    Translator.keep_warm)."""

    def __init__(self, host: str, timeout: float = 10.0, keep: int = 6, max_idle_s: float = 55.0,
                 share: "WarmPool | None" = None):
        self.host, self.timeout, self.keep, self.max_idle_s = host, timeout, keep, max_idle_s
        # share: sertifika bağlamı o havuzunkiyle ortaktır. Bağlamın kurulması Windows'ta sertifika deposunu
        # okur (yavaş); ikinci hizmetin ilk bağlantısı bunu bir daha beklemesin.
        self._share = share
        self._lock = threading.Lock()
        self._idle: list[tuple[float, http.client.HTTPSConnection]] = []   # (son kullanım, bağlantı); sonuncu en sıcak
        self._ctx: ssl.SSLContext | None = None
        self.opened = 0        # açılan bağlantı sayısı (her biri bir el sıkışma)
        self.reused = 0        # açık bağlantıdan giden istek sayısı
        self.stale = 0         # açık sanılıp kopuk çıkan bağlantı sayısı

    def _context(self) -> ssl.SSLContext:
        if self._share is not None:
            return self._share._context()
        with self._lock:
            if self._ctx is None:
                self._ctx = ssl.create_default_context()
            return self._ctx

    def take(self, fresh: bool = False, cold_s: float | None = None) -> tuple[http.client.HTTPSConnection, bool]:
        """(bağlantı, açık mıydı). Olağan istek en sıcak açık bağlantıyı alır; yoksa yenisi açılır.
        fresh: yeni bağlantı açılır (açık sanılan kopuk çıktıysa).
        cold_s: ısıtma için: cold_s'den uzun süredir boşta duran en eski bağlantı alınır; öylesi yoksa (hepsi
        sıcaksa) yenisi açılır."""
        now = time.monotonic()
        dead = []
        conn = None
        if not fresh:
            with self._lock:
                while self._idle:
                    if cold_s is not None and now - self._idle[0][0] <= cold_s:
                        break                     # en eskisi de sıcak: ısıtılacak açık bağlantı yok
                    used, cand = self._idle.pop(-1 if cold_s is None else 0)
                    if now - used <= self.max_idle_s:
                        conn = cand
                        self.reused += 1
                        break
                    dead.append(cand)             # çok bekledi: sunucu kapatmış olabilir
        for old in dead:
            self.close(old)
        if conn is not None:
            return conn, True
        ctx = self._context()
        with self._lock:
            self.opened += 1
        return http.client.HTTPSConnection(self.host, timeout=self.timeout, context=ctx), False

    def give(self, conn) -> None:
        """İşi biten sağlam bağlantı geri konur (en üste)."""
        extra = []
        with self._lock:
            self._idle.append((time.monotonic(), conn))
            while len(self._idle) > self.keep:
                extra.append(self._idle.pop(0)[1])
        for old in extra:
            self.close(old)

    @staticmethod
    def close(conn) -> None:
        try:
            conn.close()
        except Exception:
            pass

    def warm_count(self, within_s: float) -> int:
        """Son within_s saniye içinde kullanılmış (sıcak) açık bağlantı sayısı."""
        now = time.monotonic()
        with self._lock:
            return sum(1 for used, _c in self._idle if now - used <= within_s)

    def close_all(self) -> None:
        with self._lock:
            conns, self._idle = [c for _t, c in self._idle], []
        for conn in conns:
            self.close(conn)

    def counts(self) -> dict:
        with self._lock:
            return {"yeni": self.opened, "acik": self.reused, "kopuk": self.stale}


LENGTH_BUCKETS = ((25, "1-25"), (60, "26-60"), (120, "61-120"))   # (en çok harf, ad); daha uzunu "121+"


def length_bucket(chars: int) -> str:
    """Yazının uzunluk dilimi (performans raporundaki "uzunluğa göre süre" satırı için)."""
    for limit, label in LENGTH_BUCKETS:
        if chars <= limit:
            return label
    return "121+"


def _starts_lower(piece: str) -> bool:
    """Parça küçük harfle mi başlıyor (baştaki tırnak, parantez ve boşluk sayılmaz)?"""
    for ch in piece:
        if ch.isalpha():
            return ch.islower()
        if ch.isdigit():
            return False
    return False


def sentence_groups(text: str, part_min: int = 30, max_parts: int = 4) -> list[str]:
    """Yazının ayrı ayrı (aynı anda) istenecek parçaları: cümleleri. part_min harften kısa cümle tek başına
    istenmez, sonrakiyle (sondaysa öncekiyle) birlikte kalır: "Careful now." gibi kısa söz tek başına hem kötü
    çevrilir hem dili yanlış algılanabilir, kazancı da olmaz. Küçük harfle başlayan parça cümle başı değildir
    ('"Run!" and then he left.', "I thought... and then I knew."): öncekinin devamıdır, ondan ayrılmaz. En çok
    max_parts parça: fazlası komşularıyla, uzunlukları dengeli olacak biçimde birleşir. Bölünmeyen yazı tek
    parçadır."""
    groups: list[str] = []
    buf = ""
    for piece in split_sentences(text):
        if not buf and groups and _starts_lower(piece):
            groups[-1] = f"{groups[-1]} {piece}"    # cümlenin devamı
            continue
        buf = f"{buf} {piece}" if buf else piece
        if len(buf) >= part_min:
            groups.append(buf)
            buf = ""
    if buf:
        if groups:
            groups[-1] = f"{groups[-1]} {buf}"
        else:
            groups.append(buf)
    if len(groups) > max(1, max_parts):
        target = sum(len(g) for g in groups) / max_parts
        merged: list[str] = []
        buf = ""
        for group in groups:
            buf = f"{buf} {group}" if buf else group
            if len(buf) >= target and len(merged) < max_parts - 1:
                merged.append(buf)
                buf = ""
        if buf:
            merged.append(buf)
        groups = merged
    return groups


def parse_google_response(data) -> tuple[str, str | None]:
    """translate_a/single?client=gtx&dt=t yanıtını çözer: (çeviri, algılanan dil)."""
    if not isinstance(data, list) or not data:
        raise TranslationError("Google'dan beklenmeyen yanıt")
    pieces = []
    for part in data[0] or []:
        if isinstance(part, list) and part and isinstance(part[0], str):
            pieces.append(part[0])
    detected = data[2] if len(data) > 2 and isinstance(data[2], str) else None
    return "".join(pieces), detected


def parse_microsoft_response(data, count: int, sure: float = 0.9) -> list[tuple[str, str | None]]:
    """Microsoft'un yanıtını çözer: istenen `count` yazının her biri için (çeviri, algılanan dil), aynı sırayla.

    Yanıt (gerçek bir bilgisayardan denendi):
      [{"detectedLanguage": {"language": "en", "score": 1.0}, "translations": [{"text": "…", "to": "tr", …}]}, …]
    "detectedLanguage" yalnızca kaynak dil verilmediğinde gelir. Algılama kısa yazıda yanılabiliyor ("No." İspanyolca
    sayıldı, güven 0,7; çevirisi yine doğruydu): güveni `sure`den düşük algılama bildirilmez (None), yoksa ekran
    okuyucu yazıyı "beklenmeyen dil" diye atardı. Biçim beklenen gibi değilse TranslationError."""
    if not isinstance(data, list) or len(data) != count:
        raise TranslationError("Microsoft'tan beklenmeyen yanıt")
    out = []
    for item in data:
        try:
            text = item["translations"][0]["text"]
        except (KeyError, IndexError, TypeError):
            raise TranslationError("Microsoft'tan beklenmeyen yanıt") from None
        if not isinstance(text, str):
            raise TranslationError("Microsoft'tan beklenmeyen yanıt")
        found = item.get("detectedLanguage")
        lang = found.get("language") if isinstance(found, dict) else None
        score = found.get("score") if isinstance(found, dict) else None
        if not isinstance(lang, str) or not lang:
            lang = None
        elif isinstance(score, (int, float)) and not isinstance(score, bool) and score < sure:
            lang = None
        out.append((text, lang))
    return out


_TURKIC_UPPER = {"i": "İ", "ı": "I"}


def match_first_capital(source: str, translation: str, target: str = "") -> str:
    """Özgün yazı büyük harfle başlıyorsa çeviri de büyük harfle başlar. Microsoft eşya adlarını küçük harfle
    veriyor ("Stew" → "güveç", "Liquid Escape" → "sıvı kaçışı"). Rakamla başlayan çeviriye dokunulmaz."""
    first = next((ch for ch in source if ch.isalnum()), "")      # (baştaki tırnak, köşeli ayraç sayılmaz)
    if not first.isupper():
        return translation
    for i, ch in enumerate(translation):
        if ch.isdigit():
            return translation
        if ch.isalpha():
            if not ch.islower():
                return translation
            upper = _TURKIC_UPPER.get(ch) if langs.base_code(target) in ("tr", "az") else None
            return translation[:i] + (upper or ch.upper()) + translation[i + 1:]
    return translation


_LOWER_WORD = re.compile(r"\b[a-zçğıöşü]{2,}\b")
_MID_CAPITAL = re.compile(r"(?<=[a-zçğıöşü0-9%,;] )([A-ZÇĞİÖŞÜ])([a-zçğıöşü]+)")


def google_parts(data) -> list[tuple[str, str]]:
    """Yanıttaki parçalar (genellikle cümle cümle): [(çevirisi, özgünü)]."""
    out = []
    if isinstance(data, list) and data:
        for part in data[0] or []:
            if isinstance(part, list) and part and isinstance(part[0], str):
                out.append((part[0], part[1] if len(part) > 1 and isinstance(part[1], str) else ""))
    return out


def looks_untranslated(translated: str, original: str) -> bool:
    """Google bu cümleyi hiç çevirmeden geri mi verdi? Yalnızca cümle gibi duran yazılar sayılır (en az üç sözcük,
    en az ikisi küçük harfli): özel adlar ("Black Tar") ve sayılar zaten olduğu gibi kalır.
    Örnek: "Increases Grey Health Conversion by 20% and Grey Health Regen by 2 per second." çevrilmeden geldi,
    ardındaki cümle çevrilmişti; şeritte yarısı İngilizce, yarısı Türkçe bir açıklama duruyordu."""
    a, b = " ".join((translated or "").split()), " ".join((original or "").split())
    if not b or a.lower() != b.lower():
        return False
    return len(b.split()) >= 3 and len(_LOWER_WORD.findall(b)) >= 2


def soften_title_words(text: str) -> str:
    """Cümlenin ortasındaki Büyük Harfle Başlayan sözcükleri küçültür ("by 20% and Grey Health Regen" → "... and grey
    health regen"): Google böyle terimleri özel ad sayıp cümleyi çevirmeden bırakabiliyor."""
    prev = None
    while prev != text:
        prev = text
        text = _MID_CAPITAL.sub(lambda m: m.group(1).lower() + m.group(2), text)
    return text


def split_for_request(text: str, limit: int = 1500) -> list[str]:
    """Uzun metni paragraf/cümle sınırlarından istek boyutuna uygun parçalara böler."""
    if len(text) <= limit:
        return [text]
    units: list[str] = []
    for para in text.split("\n"):
        if len(para) <= limit:
            units.append(para)
            continue
        for sent in re.split(r"(?<=[.!?。！？])\s+", para):
            while len(sent) > limit:
                units.append(sent[:limit])
                sent = sent[limit:]
            if sent:
                units.append(sent)
    chunks: list[str] = []
    cur = ""
    for unit in units:
        candidate = unit if not cur else cur + "\n" + unit
        if len(candidate) <= limit:
            cur = candidate
        else:
            if cur:
                chunks.append(cur)
            cur = unit
    if cur:
        chunks.append(cur)
    return chunks


MODES = ("online", "offline", "fast")


class Translator:
    """Çeviri üç kipte çalışır (translator.mode):
      "online"  — çevrim içi: Google (ya da translator.engine'deki motor). Google istekleri sınırlarsa (HTTP 429)
                  ya da yanıt vermezse yedek çevrim içi hizmete (Microsoft; translator.backup_engine) geçilir.
                  Hiçbiri yanıt vermiyorsa (internet yok) kendiliğinden çevrim dışı modele düşer (model
                  indirilmişse) ve internet gelince geri döner.
      "offline" — çevrim dışı: bilgisayardaki model (bkz. yerel_ceviri). Model hazır değilse ya da bir dili
                  bilmiyorsa çevrim içi motor kullanılır.
      "fast"    — hızlı: canlı ekran çevirisinde yeni yazı önce bilgisayardaki modelle çevrilip gösterilir, çevrim
                  içi çeviri gelince onun yerine geçer (bkz. translate_quick). Geri kalan her şeyde (tek seferlik
                  çeviri, internet kesintisi) çevrim içi kip gibi davranır; mode() de "online" verir.
                  Ölçüm: Google açık bağlantıdan da ortalama 498 ms'de
                  yanıt veriyor, bilgisayardaki model 201 ms'de; önbellekte olmayan yazının şeridi çevrim içi kipte
                  ortalama 1,15 sn'de, çevrim dışında 0,66 sn'de (ortanca) geliyordu.

    Çeviriler bellekte saklanır; hangi motor çevirdiyse onun adıyla (çevrim dışının çevirisi, internet gelince
    Google'ınkinin yerine geçmez). Ekrandaki oyun yazılarının çevirileri (persist=True ile istenenler) diske de
    yazılır (ayarlar dosyasının yanında, ceviri_onbellek.json): bir kez çevrilen yazı (menü, eşya açıklaması,
    düğme) sonraki açılışlarda da anında gelir."""

    SAVE_EVERY = 25        # bu kadar yeni çeviri birikince diske yazılır
    SAVE_AFTER_S = 20.0    # ya da en son yazmadan bu kadar sonra (yeni çeviri varsa)
    HEDGE_THREADS = 24     # Google isteklerini yapan iş parçacıkları (bağlantılar ortaktır, bkz. WarmPool)
    SENTENCE_THREADS = 6   # cümle cümle istenen yazıların, çağıranınkinin DIŞINDA aynı anda yolda olabilecek istekleri
    SPLIT_MIN_CHARS = 60   # bundan kısa yazı cümlelere bölünmez (tek istekle zaten çabuk gelir)
    SPLIT_NOVEL_MIN = 90   # hiçbir cümlesi bellekte olmayan yazı ancak bu kadar uzunsa bölünür (bkz. _google_sentences)
    SPLIT_PART_MIN = 30    # tek başına istenen parça en az bu kadar harftir (kısa cümle komşusuyla birlikte istenir)
    SPLIT_MAX_PARTS = 4    # bir yazı en çok bu kadar parça hâlinde istenir (sıcak bağlantı sayısı kadar)
    HEDGE_SLOW_FACTOR = 2.5   # Google genel olarak yavaşken istek, son isteklerin ortalamasının bu katı kadar
    HEDGE_SLOW_MAX_S = 1.5    # gecikince yinelenir (en çok bu kadar beklenir; bkz. _hedge_delay)
    TYPICAL_WEIGHT = 0.2      # son isteğin, "olağan süre" ortalamasındaki ağırlığı
    SLOW_LOG_S = 0.4       # bundan uzun süren Google isteği günlüğe yazılır (açık bağlantıdan mı, yenisinden mi gitti)
    # Isıtma istekleri GERÇEK çeviri istekleridir (Google'ın sınırına sayılır). Önceden canlı çeviri açık
    # olduğu sürece, ekranda hiç yazı olmasa da, üç bağlantı 25 sn'de bir yoklanıyordu: saatte ~340 boş istek.
    # Bir süre sonra Google istekleri reddetmeye başladı (HTTP 429). Artık yalnızca yakın zamanda Google'dan
    # çeviri alındıysa (diyalog sürüyorsa) ya da canlı çeviri yeni açıldıysa ısıtılır; yazı yokken istek gitmez.
    WARM_CONNS = 2         # ... sıcak tutulan bağlantı sayısı (bir kutuda birkaç yeni yazı olur)
    WARM_AFTER_S = 40.0    # bu kadar boşta kalan bağlantı küçük bir istekle yoklanır (bağlantı 55 sn'de eskir)
    WARM_ACTIVE_S = 120.0  # en son Google çevirisinden (ya da canlı çevirinin açılmasından) bu kadar sonra ısıtma durur
    PING_QUERY = urllib.parse.urlencode({"client": "gtx", "sl": "en", "tl": "tr", "dt": "t", "q": "ok"})
    DOWN_S = 20.0          # çevrim içi motor yanıt vermeyince bu kadar süre sonra arka planda yeniden yoklanır
    DOWN_AFTER = 2         # art arda bu kadar çeviri çevrim içi yapılamayınca "internet yok" sayılır (tek bir yavaş
    #                        istek yüzünden kip değişmesin; o yazı yine çevrim dışı modelle çevrilir)
    # Google "çok fazla istek" dediğinde (HTTP 429) beklenen süreler: her yeni redde bir sonraki basamak. Beklerken
    # Google'a HİÇ istek gitmez (20 sn'de bir yoklamak sınırı uzatmaktan başka işe yaramıyordu); süre dolunca tek
    # bir istekle denenir. Sınırın ne kadar süreceğini Google söylemez ("Retry-After" gelirse ve basamaktan
    # uzunsa o kadar beklenir).
    LIMIT_STEPS_S = (120.0, 300.0, 600.0, 1200.0, 1800.0, 3600.0)
    LIMIT_MAX_S = 6 * 3600.0   # "Retry-After" ne derse desin en çok bu kadar beklenir
    LIMIT_TRIAL_S = 15.0       # süre dolunca geçen TEK deneme isteğinin sonucu bu kadar beklenir (ötekiler bekler)
    LIMIT_FORGET_S = 1800.0    # sınır kalktıktan bu kadar sonra basamak sıfırlanır (yeniden 2 dakikadan başlar)
    LIMIT_QUIET_S = 3600.0     # sınır kalktıktan sonra bu kadar süre ısıtma isteği gönderilmez (istek sayısı az kalsın)
    # Yedek çevrim içi hizmet (Microsoft). Google bütün istekleri reddedebilir; bilgisayardaki modelin
    # çevirisi ise belirgin kötüdür. Bu yüzden sıra: önce Google; sınıra takılırsa kendiliğinden ikinci çevrim içi
    # hizmet; çevrim dışı model yalnızca internet hiç yokken.
    BACKUP_THREADS = 12        # yedek hizmetin isteklerini yapan iş parçacıkları (yanıt süresi sınırlanabilsin diye)
    BACKUP_CHUNK = 1500        # tek öğede en çok bu kadar harf gönderilir (uzun yazı aynı istekte parçalar hâlinde;
    #                            1655 harflik tek öğe kesilmeden çevrildi)
    BACKUP_SURE = 0.9          # dil algılamasının güveni bundan düşükse algılanan dil bildirilmez
    BACKUP_FAILS = 2           # art arda bu kadar istek olmayınca yedek hizmet bir süre denenmez
    BACKUP_STEPS_S = (60.0, 300.0, 900.0, 3600.0)   # ... o süreler (her seferinde bir sonraki basamak)
    BACKUP_REFUSED = (429, 403)   # yedek hizmetin "çok fazla istek / kota doldu" yanıtları: hemen beklemeye geçilir
    # Google sınır koymadan da yanıt vermeyebilir (zaman aşımı, sunucu hatası): art arda GOOGLE_FAILS yazıyı Google
    # çeviremeyip yedek hizmet çevirdiyse Google bir süre hiç denenmez (her yazı önce onu bekleyip gecikmesin).
    GOOGLE_FAILS = 2
    GOOGLE_STEPS_S = (60.0, 300.0, 900.0)
    # Google YAVAŞKEN yedek hizmetle yarış. Google sınır koymadan da yavaşlayabilir (yanıt ~0,8 sn);
    # Microsoft o sırada 70-280 ms'de yanıt verebilir. Google'ın yanıtı translator.backup_after_s (0,25 sn)
    # içinde gelmezse aynı yazı yedek hizmete de sorulur; hangisi önce gelirse o gösterilir, öteki atılır (gösterilen
    # çeviri sonradan değişmez; bellekte de gösterilen kalır). Google o sırada genel olarak yavaşsa (son isteklerinin
    # ortalaması RACE_NOW_S'yi geçtiyse) o süre de beklenmez: ikisine aynı anda sorulur. Google'a istek yine gider
    # (süresi ölçülür): hızlanınca yeniden önce o beklenir.
    # Ölçüm (aynı 28 cümle iki hizmete de gönderilerek):
    # Microsoft 110-243 ms (ortalama 150); Google'ın 20 yanıtı 88-242 ms, 8'i 378-995 ms (ortalama 290). Google'ın
    # süresi iki tepeli: hızlı yanıtları Microsoft'unkinden kısa, yavaşları 0,4-1 sn. Çeyrek saniyelik süre hızlı
    # yanıtların hemen hepsini kapsar; yavaş kalanı Microsoft kurtarır.
    RACE_THREADS = 16          # yarışan iki isteği bekleyen iş parçacıkları
    RACE_NOW_S = 0.45          # Google'ın olağan süresi bunu geçtiyse yedek hizmete beklemeden sorulur

    def __init__(self, cfg, offline: LocalTranslator | None = None):
        self.cfg = cfg
        self._cache: OrderedDict = OrderedDict()
        self._lock = threading.Lock()
        self._conns = WarmPool(GOOGLE_HOST)   # Google'a açık duran bağlantılar (iş parçacıkları arasında ortak)
        self._ms_conns = WarmPool(MS_HOST, share=self._conns)   # yedek hizmete (Microsoft) açık duran bağlantılar
        self._ms_pool: concurrent.futures.ThreadPoolExecutor | None = None
        self._ms_until = 0.0              # yedek hizmet en erken ne zaman yeniden denenir (0: beklenmiyor)
        self._ms_level = 0                # ... sıradaki bekleme basamağı (bkz. BACKUP_STEPS_S)
        self._ms_fails = 0                # ... art arda olmayan istek sayısı
        self._ms_pause_t = 0.0            # ... en son beklemeye geçilen an (0: hiç)
        self._ms_seen = False             # ... bu oturumda çeviri verdi mi (günlüğe bir kez yazılır)
        self._g_until = 0.0               # Google yanıt vermiyor (sınır değil): en erken ne zaman yeniden denenir
        self._g_level = 0                 # ... sıradaki bekleme basamağı (bkz. GOOGLE_STEPS_S)
        self._g_fails = 0                 # ... art arda Google'ın çeviremeyip yedek hizmetin çevirdiği yazı sayısı
        self._race_pool: concurrent.futures.ThreadPoolExecutor | None = None   # bkz. _google_first
        self._render_pool: concurrent.futures.ThreadPoolExecutor | None = None   # bkz. _learn_rendering
        self._render_skip: dict = {}              # (motor, kaynak, hedef, yazı) → bu ana dek yeniden sorulmaz
        self._race_warned: set = set()    # ... yarışta yedek hizmetin veremediği yanıtların nedenleri (günlüğe birer kez)
        self._warming = threading.Lock()  # aynı anda tek ısıtma
        self._hedge_pool: concurrent.futures.ThreadPoolExecutor | None = None
        self._sent_pool: concurrent.futures.ThreadPoolExecutor | None = None
        self._sent_slots = threading.BoundedSemaphore(self.SENTENCE_THREADS)
        self.hedged = 0                   # tanı: kaç istek yavaş kaldığı için ikinci kez gönderildi
        self._typical_s: float | None = None   # son Google isteklerinin olağan süresi (kayan ortalama, sn)
        self._disk_path: Path | None = None
        self._persist: set = set()        # diske yazılacak kayıtların anahtarları
        self._dirty = 0
        self._saved_t = time.monotonic()
        self.on_status = None             # (metin, seviye): ayarlardaki "Çeviri" satırı
        self.on_event = None              # (metin, seviye): bir kez söylenecek olaylar (internet kesildi, model hazır…)
        self._local_state = None          # çevrim dışı modelin en son bildirilen durumu
        self.offline = offline if offline is not None else LocalTranslator(cfg, on_status=self._local_status)
        self._down = False                # çevrim içi motor yanıt vermiyor: çevrim dışı model kullanılıyor
        self._quick_warned: set = set()   # hızlı kip: modelin çeviremediği durumlar (günlüğe birer kez yazılır)
        self._down_until = 0.0            # ... en erken ne zaman yeniden yoklanır
        self._online_fails = 0            # art arda çevrim içi yapılamayan çeviri sayısı
        self._limited = False             # Google istekleri sınırlıyor (HTTP 429): bekleme süresince istek gitmez
        self._limit_until = 0.0           # ... en erken ne zaman TEK bir istekle yeniden denenir
        self._limit_level = 0             # ... sıradaki bekleme basamağı (bkz. LIMIT_STEPS_S)
        self._limit_hit_t = 0.0           # ... en son reddin sayıldığı an (aynı andaki öteki retler yeniden sayılmaz)
        self._limit_ok_t = 0.0            # ... sınırın en son kalktığı an (0: hiç kalkmadı)
        self._limit_clock = ""            # ... yeniden denenecek saat ("04:12"; durum yazısı için)
        self._warm_since = 0.0            # en son çevrim içi çevirinin (ya da canlı çevirinin açılmasının) anı (0: hiç)
        self._mode_thread: threading.Thread | None = None
        self._probing = False
        self._stats: dict[str, list] = {}   # motor → [istek, toplam ms, en uzun ms, hata]
        self._counts: Counter = Counter()   # "önbellek", "yerele düşen", "çevrim içine düşen"
        # Performans raporu için örnekler: ekran yazısı → {motor: (çeviri, ms)}. Yalnız ekrandaki oyun yazıları
        # (persist=True).
        self._samples: OrderedDict = OrderedDict()
        self._load_disk()

    # --- kip ve durum ---------------------------------------------------------
    def mode_name(self) -> str:
        """Seçili kip: "online" | "offline" | "fast"."""
        mode = str(self.cfg.get("translator.mode") or "online").lower()
        return mode if mode in MODES else "online"

    def mode(self) -> str:
        """Çevirinin yolu: "offline" (önce bilgisayardaki model) ya da "online" (hızlı kip de çevrim içidir)."""
        return "offline" if self.mode_name() == "offline" else "online"

    def fast(self) -> bool:
        return self.mode_name() == "fast"

    def online_engine(self) -> str:
        engine = str(self.cfg.get("translator.engine") or "google").lower()
        return engine if engine in ("google", "deepl", "ollama") else "google"

    def backup_enabled(self) -> bool:
        """Yedek çevrim içi hizmet (Microsoft) açık mı? translator.backup_engine: "microsoft" (varsayılan) | ""."""
        return str(self.cfg.get("translator.backup_engine", BACKUP_ENGINE) or "").strip().lower() == BACKUP_ENGINE

    def _backup_ready(self) -> bool:
        """Yedek hizmet şu an denenebilir mi (açık ve bekletilmiyor)?"""
        return self.backup_enabled() and time.monotonic() >= self._ms_until

    def _online_engines(self) -> list[str]:
        """Çevrim içi motorlar, denenecekleri sırayla: seçili motor, (o Google değilse) Google, sonra yedek hizmet."""
        engine = self.online_engine()
        online = [engine] if engine == "google" else [engine, "google"]
        if self.backup_enabled():
            online.append(BACKUP_ENGINE)
        return online

    def _report(self, text: str, level: str = "info") -> None:
        cb = self.on_status
        if cb is None:
            return
        try:
            cb(text, level)
        except Exception:
            log.debug("Çeviri durumu bildirilemedi", exc_info=True)

    def _event(self, text: str, level: str = "info") -> None:
        cb = self.on_event
        if cb is None:
            return
        try:
            cb(text, level)
        except Exception:
            log.debug("Çeviri olayı bildirilemedi", exc_info=True)

    def _local_status(self, text: str, level: str = "info") -> None:
        """Çevrim dışı model durum bildirdi: "Çeviri" satırı kipe göre yeniden yazılır; durum DEĞİŞTİYSE (indirme
        başladı/bitti, model hazır, olmadı) olay olarak da söylenir. İndirme yüzdeleri yalnız satırı tazeler."""
        state = getattr(self.offline, "state", None)
        changed = state != self._local_state
        self._local_state = state
        self._report(*self.describe())
        if changed and state != STATE_LOADING:
            if state == STATE_ERROR and self.mode() == "online":
                text += ". İnternet varken çeviri sürer; internet kesilirse çevrilemez."
            self._event(text, level)

    def describe(self) -> tuple[str, str]:
        """(durum yazısı, seviye): ayarlar penceresindeki "Çeviri" satırı."""
        local = self.offline.describe()
        state = getattr(self.offline, "state", None)
        if self.mode() == "offline":
            if self.offline.ready:
                return f"Çevrim dışı (bilgisayarda) · {local}", "ok"
            return f"Çevrim dışı seçili ama model hazır değil ({local}): şimdilik çevrim içi çevriliyor", "warn"
        name = ENGINE_NAMES[self.online_engine()]
        backup = self.backup_enabled()
        if self._limited and not self._down and self.online_engine() == "google" and self._backup_ready():
            again = f" · Google yeniden denenecek: {self._limit_clock}" if self._limit_clock else ""
            return f"Google çeviri isteklerini geçici olarak sınırlıyor: Microsoft çeviriyor{again}", "ok"
        if self._limited and (self._down or (backup and self.online_engine() == "google")):
            return self._limit_text(), "warn"         # (yedek hizmet de bekletiliyor ya da hiç yok)
        if self._down:
            who = f"{name} ve Microsoft" if backup else name
            return f"İnternet yok ya da {who} yanıt vermiyor: çevrim dışı çeviri kullanılıyor", "warn"
        if self.online_engine() == "google" and time.monotonic() < self._g_until and self._backup_ready():
            return "Google şu an yanıt vermiyor: Microsoft çeviriyor", "ok"
        if self.fast():
            if self.offline.ready:
                return f"Hızlı: önce bilgisayardaki model, ardından {name} düzeltir · {local}", "ok"
            return f"Hızlı seçili ama model hazır değil ({local}): şimdilik yalnızca çevrim içi ({name})", "warn"
        online = f"Çevrim içi ({name})" + (" · yedek: Microsoft" if backup else "")
        if not self.cfg.get("translator.offline_fallback", True):
            return online, "ok"
        if self.offline.ready or self.offline.model_dir() is not None:
            return f"{online} · internet kesilirse çevrim dışı modele geçer (model hazır)", "ok"
        if state == STATE_DOWNLOADING:
            return f"{online} · çevrim dışı model {local} (~650 MB, bir kez)", "ok"
        if state == STATE_ERROR:
            return f"{online} · çevrim dışı model {local} (internet kesilirse çevrilemez)", "warn"
        return f"{online} · çevrim dışı model indirilmedi (internet kesilirse çevrilemez)", "ok"

    def set_mode(self, mode: str) -> None:
        """Kipi değiştirir: "offline" ya da "fast" seçilince model (gerekirse indirilip) yüklenir; "online"a
        dönülünce bellekten çıkarılır (bellek oyuna kalsın; internet kesilirse yeniden yüklenir). Modelle ilgili iş
        arka planda yapılır: model o sırada yükleniyorsa arayüz (ayarlar penceresi) saniyelerce donmasın."""
        mode = str(mode).lower()
        mode = mode if mode in MODES else "online"
        self.cfg.set("translator.mode", mode)
        with self._lock:
            limited = self._limited
            self._online_fails = 0
            if limited:
                # Google'ın sınırı kip değiştirmekle kalkmaz: sınır kaydı durur (yoksa her yazı yeniden Google'a
                # gider, her biri reddedilir). Kullanıcı kipi yeniden seçtiyse TEK bir istekle hemen denenir;
                # olmazsa bekleme kaldığı basamaktan sürer. Yedek hizmet de bekletiliyorsa o da yeniden denenir;
                # yedek varken sınır "internet yok" demek değildir (çevrim dışı modele geçilmez).
                self._ms_until = self._g_until = 0.0
                self._down, self._limit_until, self._down_until = not self.backup_enabled(), 0.0, 0.0
                self._limit_clock = ""            # (yazılı saat artık geçerli değil: bir sonraki yazıda denenecek)
            else:
                self._down, self._down_until, self._ms_until, self._g_until = False, 0.0, 0.0, 0.0

        def job() -> None:
            try:
                if mode in ("offline", "fast"):
                    self.offline.ensure_async(download=True, load=True, force=True)
                elif self.mode_name() == "online":    # (bu arada yeniden başka kip seçilmediyse)
                    if not limited:                   # (sınır sürerken çeviren odur: bellekten atılmaz)
                        self.offline.unload()
                    self.prepare(force=True)
            except Exception:
                log.exception("Çeviri kipi değiştirilirken hata")
            self._report(*self.describe())
        self._report(*self.describe())
        self._mode_thread = threading.Thread(target=job, name="ceviri-kip", daemon=True)
        self._mode_thread.start()

    def prepare(self, force: bool = False) -> None:
        """Açılışta: çevrim dışı ve hızlı kipte modeli yükler; çevrim içi kipte, internet kesilince kullanılabilsin
        diye modeli (yoksa) arka planda indirir (translator.offline_auto_download)."""
        if self.mode_name() in ("offline", "fast"):
            self.offline.ensure_async(download=True, load=True, force=force)
        elif self.cfg.get("translator.offline_fallback", True) and self.cfg.get("translator.offline_auto_download", True):
            self.offline.ensure_async(download=True, load=False, force=force)

    def _fallback_possible(self) -> bool:
        """Çevrim içi motor yanıt vermezse çevrim dışı model kullanılabilir mi (yüklü ya da diskte hazır)?"""
        if not self.cfg.get("translator.offline_fallback", True):
            return False
        return self.offline.ready or self.offline.model_dir() is not None

    def _order(self) -> list[str]:
        """Motorların deneneceği sıra. Çevrim içi kipte: Google, yedek hizmet (Microsoft), en son bilgisayardaki
        model. Çevrim içi motorların hiçbiri yanıt vermiyorsa (internet yok) model öne geçer ve internet arka planda
        yoklanır. Sınır koymuş Google ya da bekletilen yedek hizmet listede kalır; onlara istek GİTMEZ (bkz.
        translate: _google_held, _backup_ready)."""
        online = self._online_engines()
        if self.mode() == "offline":
            return ["local"] + online
        if not self.cfg.get("translator.offline_fallback", True):
            return online
        if self._down and self.offline.ready:
            if time.monotonic() >= self._down_until:
                self._probe_async()           # internet geldi mi: arka planda yoklanır, çeviri bekletilmez
            return ["local"] + online
        return online + ["local"]

    def _local_usable(self, wait: bool = True) -> bool:
        """Çevrim dışı model kullanılabilir mi. Diskte olup yüklü değilse: wait ise şimdi yüklenir (bir kez, birkaç
        saniye; başka çare yokken), değilse arka planda yüklenmeye başlar ve bu çeviri sıradaki motora bırakılır."""
        if self.offline.ready:
            return True
        if self.offline.model_dir() is None:
            if self.mode_name() in ("offline", "fast"):
                self.offline.ensure_async(download=True, load=True)
            return False
        if wait:
            return self.offline.load()
        self.offline.ensure_async(download=False, load=True)
        return False

    def _probe_async(self) -> None:
        with self._lock:
            if self._probing:
                return
            self._probing = True
            self._down_until = time.monotonic() + self.DOWN_S

        def job() -> None:
            # Önce Google (sınır sürüyorsa ona istek gitmez; süre dolduysa bu istek deneme isteğidir), olmazsa yedek
            # hizmet: hangisi yanıt verirse çevrim içine dönülür.
            try:
                for eng in self._online_engines():
                    try:
                        if eng == "google" and not self._google_held():
                            self._google_fetch(self.PING_QUERY)
                        elif eng == BACKUP_ENGINE and self._backup_ready():
                            self._backup_call(["ok"], "en", "tr")
                        else:
                            continue
                    except Exception as exc:
                        log.debug("İnternet hâlâ yok (%s): %s", eng, exc)
                        continue
                    self._online_ok(google=eng == "google")
                    break
            finally:
                self._probing = False
        threading.Thread(target=job, name="ceviri-yokla", daemon=True).start()

    def _online_failed(self) -> None:
        """Bir çeviri çevrim içi yapılamadı, çevrim dışı model çevirdi. Art arda DOWN_AFTER kez olunca "internet
        yok" sayılır: sonraki yazılar Google beklenmeden çevrim dışı çevrilir, arada bir Google yoklanır."""
        with self._lock:
            self._online_fails += 1
            flip = not self._down and self._online_fails >= self.DOWN_AFTER
            if flip:
                self._down = True
            # (Sınırda Google'ın bekleme süresi bellidir: kısaltılmaz. Yedek hizmet varsa yoklanan odur: Google'a
            # süresi dolmadan istek gitmez, bkz. _limit_gate.)
            if self._down and (not self._limited or self.backup_enabled()):
                self._down_until = time.monotonic() + self.DOWN_S
        if flip:
            log.warning("Çevrim içi çeviri yanıt vermiyor: çevrim dışı modele geçildi")
            text, level = self.describe()
            self._report(text, level)
            self._event(text, level)

    def _online_ok(self, google: bool = True, trial: bool = False) -> None:
        """Çevrim içi motor yanıt verdi. google: yanıt veren Google mı. trial: bu yanıt, sınırın bekleme süresi
        dolunca gönderilen deneme isteğinin mi (bkz. _limit_gate).

        Google'ın sınırı yalnızca DENEME isteği yanıt alınca kalkar. Sınır kaydedilmeden önce gönderilmiş bir isteğin
        o sırada gelen olumlu yanıtı sınırı kaldırmaz: Google bir anda gelen isteklerin bir kısmını reddedip bir
        kısmını yanıtlıyorsa durum "sınırladı / yeniden yanıt veriyor" diye gidip gelmesin. Başka bir motor (DeepL)
        çevirdiyse de Google'ın sınırı sürüyor olabilir."""
        with self._lock:
            if self._limited and google and not trial:
                return
            self._online_fails = 0
            was_limited = self._limited and google
            was_down, self._down, self._down_until = self._down, False, 0.0
            if was_limited:
                self._limited, self._limit_until, self._limit_clock = False, 0.0, ""
                self._limit_ok_t = time.monotonic()
        if was_limited:
            log.info("Google yeniden yanıt veriyor: çevrim içi çeviriye dönüldü")
            self._report(*self.describe())
            self._event("Google yeniden yanıt veriyor: çevrim içi çeviriye dönüldü", "ok")
        elif was_down:
            log.info("Çevrim içi çeviri yeniden yanıt veriyor")
            self._report(*self.describe())
            self._event("İnternet geldi: yeniden çevrim içi çevriliyor", "ok")

    # --- Google'ın istek sınırı (HTTP 429) --------------------------------------
    def limited(self) -> bool:
        """Google şu an istekleri sınırlıyor mu (bekleme sürüyor mu)?"""
        return self._limited

    def _limit_text(self) -> str:
        """Durum yazısı: Google istekleri sınırlarken. (İnternet çalışıyordur: "internet yok" denmez.)"""
        again = f" · yeniden deneme {self._limit_clock}" if self._limit_clock else ""
        head = "Google çeviri isteklerini geçici olarak sınırlıyor (internetiniz çalışıyor)"
        if self.backup_enabled():             # (buraya yalnızca yedek hizmet de çeviremiyorken gelinir)
            head = "Google çeviri isteklerini geçici olarak sınırlıyor, Microsoft da yanıt vermiyor"
        if self._fallback_possible():
            return f"{head}: bilgisayardaki model çeviriyor{again}"
        return f"{head}: çevrim dışı model olmadığı için şimdilik çevrilemiyor{again}"

    def _google_held(self) -> bool:
        """Google sınır koydu ve bekleme süresi dolmadı (ya da Google art arda yanıt vermediği için bekletiliyor):
        bu yazı için Google'a hiç gidilmez, sıradaki motora geçilir. Süre dolduysa False: sıradaki istek deneme
        isteği olarak gider (bkz. _limit_gate)."""
        now = time.monotonic()
        return (self._limited and now < self._limit_until) or now < self._g_until

    def _google_failed(self) -> None:
        """Google bir yazıyı çeviremedi (sınır değil: zaman aşımı, hata), yedek hizmet çevirdi. Art arda GOOGLE_FAILS
        kez olunca Google bir süre denenmez; süre dolunca ilk yazıyla yeniden denenir."""
        now = time.monotonic()
        with self._lock:
            self._g_fails += 1
            if self._g_fails < self.GOOGLE_FAILS or now < self._g_until:
                return
            last = len(self.GOOGLE_STEPS_S) - 1
            wait = self.GOOGLE_STEPS_S[min(self._g_level, last)]
            self._g_level = min(self._g_level + 1, last)
            self._g_until = now + wait
        log.warning("Google yanıt vermiyor: %d dk Microsoft çevirecek, sonra Google yeniden denenecek",
                    max(1, round(wait / 60.0)))
        self._report(*self.describe())

    def _google_answered(self) -> None:
        """Google çeviri verdi: yanıt vermediği için tutulan sayaçlar sıfırlanır."""
        if not self._g_fails and not self._g_level and not self._g_until:
            return
        with self._lock:
            was_held = self._g_until > 0.0
            self._g_fails, self._g_level, self._g_until = 0, 0, 0.0
        if was_held:
            log.info("Google yeniden yanıt veriyor")
            self._report(*self.describe())

    def _limit_gate(self) -> bool:
        """Google sınır koyduysa bekleme süresince Google'a istek GÖNDERİLMEZ: RateLimited fırlatır (gönderilen her
        istek reddedilir, sınırı da uzatabilir). Süre dolunca TEK bir istek deneme olarak geçer (True döner); onun
        sonucu belli olana kadar (LIMIT_TRIAL_S) ötekiler beklemeyi sürdürür (yinelenen istek, ısıtma, öteki
        şeritler). Sınır yoksa False döner (olağan istek)."""
        if not self._limited:
            return False
        now = time.monotonic()
        with self._lock:
            if not self._limited:
                return False
            if now >= self._limit_until:
                self._limit_until = now + self.LIMIT_TRIAL_S
                self._down_until = max(self._down_until, self._limit_until)
                return True
            self._counts["sınırda gönderilmeyen"] += 1
        raise RateLimited("Google istekleri sınırlıyor: bekleniyor", sent=False)

    def _limit_hit(self, sent_t: float, retry_after: float | None = None, status: int = 429) -> None:
        """Google isteği "çok fazla istek" diye geri çevirdi (HTTP 429). sent_t: isteğin gönderildiği an.

        Görülen durum: Google ilk istekten başlayarak her isteği 429 ile reddetti. Program
        bunu "İnternet yok ya da Google yanıt vermiyor" diye bildirdi (internet çalışıyordu) ve 20 sn'de bir yeniden
        yokladı; her yoklama da bir istekti. Önceki oturumlarda ekranda çok yazı varken saatte 2-3 bin istek
        gidiyordu, üstüne canlı çeviri açık olduğu sürece saatte ~340 ısıtma isteği.

        Artık: durum yazısı sınırı söyler; bekleme süresince Google'a hiç istek gitmez (bkz. _limit_gate); süre
        dolunca tek istekle denenir, yine reddedilirse bir sonraki (daha uzun) basamak beklenir. Sınırın ne zaman
        kalkacağını Google söylemez. Bu sırada yazıları yedek çevrim içi hizmet (Microsoft) çevirir; o
        kapalıysa ya da o da çeviremiyorsa bilgisayardaki model."""
        now = time.monotonic()
        with self._lock:
            self._counts["sınır"] += 1
            if self._limited and sent_t <= self._limit_hit_t:
                return                        # o sırada yolda olan öteki istek: bu ret zaten sayıldı
            if self._limit_ok_t and now - self._limit_ok_t > self.LIMIT_FORGET_S:
                self._limit_level = 0         # sınır kalkalı çok oldu: baştan başlanır
            self._limit_ok_t = 0.0
            first = not self._limited
            last = len(self.LIMIT_STEPS_S) - 1
            wait = max(self.LIMIT_STEPS_S[min(self._limit_level, last)], float(retry_after or 0.0))
            wait = min(self.LIMIT_MAX_S, wait)
            self._limit_level = min(self._limit_level + 1, last)
            self._limited = True
            self._limit_hit_t = now
            self._limit_until = now + wait
            self._limit_clock = time.strftime("%H:%M", time.localtime(time.time() + wait))
            backup = self.backup_enabled() and now >= self._ms_until
            if not backup:
                # Yedek çevrim içi hizmet yok (ya da o da bekletiliyor): çeviren bilgisayardaki modeldir. Yedek
                # hizmet varsa olağan aralıkla yoklanır (bekletilen hizmete yoklama da istek göndermez).
                self._down = True
                self._down_until = now + self.DOWN_S if self.backup_enabled() else self._limit_until
                self._online_fails = max(self._online_fails, self.DOWN_AFTER)
            clock = self._limit_clock
        log.warning("Google çeviri isteklerini sınırlıyor (HTTP %d%s): %d dk Google'a istek gönderilmeyecek, "
                    "yeniden deneme %s", status,
                    "" if retry_after is None else f", önerdiği bekleme {int(retry_after)} sn",
                    max(1, round(wait / 60.0)), clock)
        if backup:
            self._report(*self.describe())
        else:
            self._report(self._limit_text(), "warn")
        if first:
            if backup:
                tail = "Bu sırada Microsoft çeviriyor."
            elif self._fallback_possible():
                tail = "Bu sırada bilgisayardaki model çeviriyor."
            else:
                tail = "Çevrim dışı model olmadığı için bu sırada çevrilemiyor."
            self._event("Google çeviri isteklerini geçici olarak sınırladı (internetiniz çalışıyor; bu bağlantıdan "
                        f"çok istek gitti). {tail} Yeniden deneme: {clock}.", "warn")

    # --- yedek çevrim içi hizmet (Microsoft) ---------------------------------------
    def _backup_ok(self) -> None:
        """Yedek hizmet yanıt verdi."""
        with self._lock:
            self._ms_fails = 0
            if self._ms_pause_t and time.monotonic() - self._ms_pause_t > self.LIMIT_FORGET_S:
                self._ms_level, self._ms_pause_t = 0, 0.0   # son bekleme çok eskide kaldı: basamak sıfırlanır

    def _backup_failed(self, exc: BaseException) -> None:
        """Yedek hizmetten çeviri alınamadı. İstekleri reddettiyse (HTTP 429/403) hemen, başka bir hata art arda
        BACKUP_FAILS kez olduysa bir süre (BACKUP_STEPS_S) hiç denenmez: her yazı önce ona gidip boşuna beklemesin.
        Bu sırada çeviren bilgisayardaki modeldir; süre dolunca yeniden denenir."""
        refused = isinstance(exc, RateLimited)
        now = time.monotonic()
        with self._lock:
            self._ms_fails += 1
            if refused:
                self._counts["yedek sınır"] += 1
            if now < self._ms_until or (not refused and self._ms_fails < self.BACKUP_FAILS):
                return                        # zaten bekletiliyor (o sırada yolda olan öteki istek) ya da ilk hata
            if self._ms_pause_t and now - self._ms_pause_t > self.LIMIT_FORGET_S:
                self._ms_level = 0
            last = len(self.BACKUP_STEPS_S) - 1
            wait = self.BACKUP_STEPS_S[min(self._ms_level, last)]
            if refused:
                wait = min(self.LIMIT_MAX_S, max(wait, float(exc.retry_after or 0.0)))
            self._ms_level = min(self._ms_level + 1, last)
            self._ms_until = now + wait
            self._ms_pause_t = now
        log.warning("Microsoft %s: %d dk Microsoft'a istek gönderilmeyecek (%s)",
                    "çeviri isteklerini sınırlıyor" if refused else "yanıt vermiyor",
                    max(1, round(wait / 60.0)), exc)
        self._report(*self.describe())

    def _backup_call(self, texts: list[str], sl: str, tl: str) -> list[tuple[str, str | None]]:
        """Yedek hizmete istek; sonucu (yanıt verdi / vermedi) hizmetin durumuna işlenir."""
        try:
            items = self._ms_get(texts, sl, tl)
        except Exception as exc:
            self._backup_failed(exc)
            raise
        self._backup_ok()
        return items

    def _microsoft(self, text: str, target: str, source: str) -> tuple[str, str | None]:
        """Yazıyı Microsoft'a çevirtir: (çeviri, algılanan dil). Uzun yazı aynı istekte parçalar hâlinde gider."""
        tl = langs.to_microsoft(target)
        sl = langs.to_microsoft(source)
        chunks = split_for_request(text, self.BACKUP_CHUNK)
        started = time.monotonic()
        items = self._backup_call(chunks, sl, tl)
        out = "\n".join(piece.strip() for piece, _lang in items).strip()
        if not out:
            raise TranslationError("Microsoft boş yanıt verdi")
        self._warm_since = time.monotonic()        # çevrim içi çeviri alındı: bağlantı bir süre hazır tutulur
        if not self._ms_seen:                      # tanı: yedek hizmet bu oturumda ilk kez çevirdi
            self._ms_seen = True
            log.info("Yedek çevrim içi hizmet (Microsoft) çeviriyor: ilk çeviri %d ms",
                     int((self._warm_since - started) * 1000))
        detected = next((lang for _piece, lang in items if lang), None) or (langs.base_code(sl) or None)
        return match_first_capital(text, out, target), detected

    def _ms_get(self, texts: list[str], sl: str, tl: str) -> list[tuple[str, str | None]]:
        """Microsoft'a istek; çevrim dışı model kullanılabiliyorsa yanıt en çok translator.online_timeout_s (2,5 sn)
        beklenir (bağlantı kopukken her yazı bağlantının zaman aşımını beklemesin)."""
        deadline = self._online_deadline(backup=True)
        if deadline is None:
            return self._ms_fetch(texts, sl, tl)
        with self._lock:
            if self._ms_pool is None:
                self._ms_pool = concurrent.futures.ThreadPoolExecutor(max_workers=self.BACKUP_THREADS,
                                                                      thread_name_prefix="ceviri-yedek")
            pool = self._ms_pool
        try:
            future = pool.submit(self._ms_fetch, texts, sl, tl)
        except RuntimeError:                  # program kapanıyor (havuz kapandı)
            return self._ms_fetch(texts, sl, tl)
        done, _pending = concurrent.futures.wait([future], timeout=deadline)
        if done:
            return future.result()
        # Yanıtsız istek havuzun iş parçacığını bağlantı zaman aşımına kadar tutar: havuz bırakılır (bkz. _google_get)
        with self._lock:
            if self._ms_pool is pool:
                self._ms_pool = None
        try:
            pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            log.debug("Yedek istek havuzu kapatılamadı", exc_info=True)
        raise TranslationError(f"Microsoft {deadline:.1f} sn içinde yanıt vermedi")

    def _ms_fetch(self, texts: list[str], sl: str, tl: str) -> list[tuple[str, str | None]]:
        """Microsoft'a tek istek: [(çeviri, algılanan dil)], gönderilen sırayla. sl boşsa dili Microsoft algılar.
        Açık duran bağlantı kullanılır (bkz. WarmPool); açık sanılan kopuk çıkarsa bir kez yenisiyle denenir.
        İstekleri reddederse (HTTP 429/403) RateLimited, başka her sorunda TranslationError."""
        query = urllib.parse.urlencode({"from": sl, "to": tl, "isEnterpriseClient": "false"})
        body = json.dumps(texts, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
        status, raw, retry = 0, b"", None
        if self.cfg.get("translator.keep_alive", True) and not urllib.request.getproxies():
            pool = self._ms_conns
            for attempt in range(2):
                conn, was_open = pool.take(fresh=attempt > 0)
                try:
                    conn.request("POST", f"{MS_PATH}?{query}", body=body, headers=headers)
                    resp = conn.getresponse()
                    raw = resp.read()
                except Exception as exc:
                    pool.close(conn)
                    if was_open and attempt == 0:  # sunucu bağlantıyı kapatmış olabilir: bir kez yenisiyle
                        with pool._lock:
                            pool.stale += 1
                        continue
                    raise TranslationError(f"Microsoft'a bağlanılamadı ({exc})") from exc
                status, retry = resp.status, _header(resp, "Retry-After")
                if status != 200 or resp.will_close:
                    pool.close(conn)
                else:
                    pool.give(conn)
                break
        else:
            req = urllib.request.Request(f"{MS_URL}?{query}", data=body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    status, raw = resp.status, resp.read()
            except urllib.error.HTTPError as exc:
                status, retry = exc.code, _header(exc.headers, "Retry-After")
            except Exception as exc:
                raise TranslationError(f"Microsoft'a bağlanılamadı ({exc})") from exc
        if status in self.BACKUP_REFUSED:
            raise RateLimited(f"Microsoft HTTP {status} (çok fazla istek)", parse_retry_after(retry))
        if status != 200:
            raise TranslationError(f"Microsoft HTTP {status}")
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise TranslationError("Microsoft'tan beklenmeyen yanıt") from None
        return parse_microsoft_response(data, len(texts), self.BACKUP_SURE)

    def _note(self, engine: str, started: float, failed: bool = False) -> None:
        ms = (time.monotonic() - started) * 1000.0
        with self._lock:
            st = self._stats.setdefault(engine, [0, 0.0, 0.0, 0])
            if failed:
                st[3] += 1
            else:
                st[0] += 1
                st[1] += ms
                st[2] = max(st[2], ms)

    def _sample(self, engine: str, text: str, translation: str, started: float) -> None:
        """Rapor için örnek: aynı yazının iki motordaki çevirisi yan yana görülebilsin."""
        if len(text) < 4 or not translation:
            return
        ms = (time.monotonic() - started) * 1000.0
        short = text if len(text) <= SAMPLE_CHARS else text[:SAMPLE_CHARS - 1] + "…"
        out = translation if len(translation) <= SAMPLE_CHARS else translation[:SAMPLE_CHARS - 1] + "…"
        with self._lock:
            item = self._samples.pop(short, None) or {}
            item[engine] = (out, ms)
            self._samples[short] = item
            while len(self._samples) > SAMPLE_TEXTS:
                # Önce yalnızca tek motorla çevrilmiş en eski yazı atılır: iki kipte de çevrilenler (raporun asıl
                # karşılaştıracağı örnekler) kalsın. Son 40 yazı tutulduğunda çevrim dışı denemenin
                # yazıları çevrim içi denemeninkileri silmiş, raporda karşılaştırılacak örnek kalmamıştı.
                single = next((k for k, v in self._samples.items() if len(v) < 2), None)
                if single is not None and single != short:
                    del self._samples[single]
                else:
                    self._samples.popitem(last=False)

    def clear_samples(self) -> None:
        with self._lock:
            self._samples.clear()

    def perf_snapshot(self) -> dict:
        """Performans raporu için sayaçların o anki kopyası."""
        with self._lock:
            engines = {name: {"istek": st[0], "ms": st[1], "en_uzun_ms": st[2], "hata": st[3]}
                       for name, st in self._stats.items()}
            counts = dict(self._counts)
            samples = [(text, dict(item)) for text, item in self._samples.items()]
        groups = int(getattr(self.offline, "groups", 0) or 0)
        if groups:                            # çevrim dışı model: aynı anda gelen istekler tek partide çevrilir
            counts["yerel parti"] = groups
            counts["yerel istek"] = int(getattr(self.offline, "grouped", 0) or 0)
            counts["yerel cümle"] = int(getattr(self.offline, "sent_new", 0) or 0)
            counts["yerel cümle bellekten"] = int(getattr(self.offline, "sent_hits", 0) or 0)
        return {"motorlar": engines, "sayaclar": counts, "kip": self.mode_name(), "kesinti": self._down,
                "sinir": self._limited, "yinelenen": self.hedged, "baglanti": self._conns.counts(),
                "yedek_baglanti": self._ms_conns.counts(),
                "yerel": self.offline.describe(), "ornekler": samples}

    # --- disk önbelleği -------------------------------------------------------
    def _disk_file(self) -> Path | None:
        if not self.cfg.get("translator.disk_cache", True):
            return None
        base = getattr(self.cfg, "path", None)
        try:
            return Path(base).with_name(CACHE_FILE) if base else None
        except TypeError:
            return None

    def _load_disk(self) -> None:
        path = self._disk_file()
        self._disk_path = path
        if path is None or not path.exists():
            return
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            items = data.get("ceviriler") if isinstance(data, dict) else None
            for item in (items or [])[-CACHE_SIZE:]:
                engine, source, target, text, translation, detected = item
                if isinstance(text, str) and isinstance(translation, str):
                    self._cache[(engine, source, target, text)] = (translation, detected)
                    self._persist.add((engine, source, target, text))
            log.info("Çeviri önbelleği: %d kayıt yüklendi (%s)", len(self._cache), path.name)
        except Exception as exc:
            log.warning("Çeviri önbelleği okunamadı (%s); boş başlanıyor", exc)

    def flush(self) -> None:
        """Yeni çevirileri diske yazar (program kapanırken de çağrılır)."""
        path = self._disk_path
        if path is None:
            return
        with self._lock:
            if not self._dirty:
                return
            items = [[k[0], k[1], k[2], k[3], v[0], v[1]] for k, v in self._cache.items() if k in self._persist]
            self._dirty = 0
            self._saved_t = time.monotonic()
        try:
            tmp = path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"surum": 1, "ceviriler": items}, fh, ensure_ascii=False)
            tmp.replace(path)
        except Exception as exc:
            log.warning("Çeviri önbelleği yazılamadı: %s", exc)

    def _remember(self, key, result, persist: bool = False) -> None:
        with self._lock:
            self._cache[key] = result
            while len(self._cache) > CACHE_SIZE:
                old, _ = self._cache.popitem(last=False)
                self._persist.discard(old)
            if not persist or self._disk_path is None or key[0] == "ollama" or not result or not result[0]:
                return                        # (yerel modelin çevirisi her seferinde değişebilir: diske yazılmaz)
            if key in self._persist:
                return
            self._persist.add(key)
            self._dirty += 1
            due = self._dirty >= self.SAVE_EVERY or time.monotonic() - self._saved_t >= self.SAVE_AFTER_S
        if due:
            self.flush()

    RENDER_WAIT_S = 0.6      # adın tek başına çevirisi en çok bu kadar beklenir (geç gelirse sonraki sefere hazırdır)
    RENDER_RETRY_S = 60.0    # öğrenilemeyen karşılık bu kadar süre yeniden sorulmaz (her yazıda beklenmesin)

    def engine_of(self, text: str, target: str, translation: str, source: str = "auto") -> str | None:
        """Bu yazının bu çevirisini hangi motor yaptı (belleğe göre: "google" | "microsoft" | "local")?
        Bilinmiyorsa None. Oyun sözlüğü, adın karşılığını cümleyi ÇEVİREN hizmetten öğrenmek için sorar."""
        text, want = (text or "").strip(), (translation or "").strip()
        if not text or not want:
            return None
        for eng in ("google", BACKUP_ENGINE, "local"):
            hit = self._lookup((eng, source or "auto", target, text))
            if hit is not None and (hit[0] or "").strip() == want:
                return eng
        return None

    def _learn_rendering(self, eng: str, text: str, target: str, source: str) -> str | None:
        """Yazıyı (bir ad ya da terim) yalnızca `eng` hizmetine TEK BAŞINA çevirtir ve belleğine yazar.

        En çok RENDER_WAIT_S beklenir: geç kalan yanıt arka planda belleğe yazılır, bir sonraki sefere hazır olur.
        Hizmet o an kullanılamıyorsa (çevrim dışı kip, internet yok, sınır, bekletiliyor) ya da az önce sorulup
        öğrenilemediyse sorulmaz. Yarışa girmez, yerine başka hizmet denenmez: istenen O hizmetin karşılığıdır."""
        if eng not in ("google", BACKUP_ENGINE) or self.mode() == "offline" or self._down:
            return None
        if eng == "google" and (self.online_engine() != "google" or self._google_held()):
            return None
        if eng == BACKUP_ENGINE and not self._backup_ready():
            return None
        key = (eng, source, target, text)
        now = time.monotonic()
        with self._lock:
            if now < self._render_skip.get(key, 0.0):
                return None
            if len(self._render_skip) > 500:
                self._render_skip = {k: v for k, v in self._render_skip.items() if v > now}
            self._render_skip[key] = now + self.RENDER_RETRY_S
            if self._render_pool is None:
                self._render_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2,
                                                                          thread_name_prefix="ceviri-ad")
            pool = self._render_pool
            self._counts["sözlük için sorulan"] += 1

        def work():
            result = (self._google(text, target, source, persist=True) if eng == "google"
                      else self._microsoft(text, target, source))
            if result and result[0]:
                self._remember(key, result, True)
            return result

        try:
            result = pool.submit(work).result(timeout=self.RENDER_WAIT_S)
        except Exception as exc:                  # zaman aşımı, hata ya da program kapanıyor: çeviri olduğu gibi kalır
            log.debug("Sözlük için karşılık öğrenilemedi (%s): %s", eng, exc)
            return None
        return result[0] if result and result[0] else None

    def renderings(self, text: str, target: str, source: str = "auto", learn: bool = True,
                   by: str | None = None) -> list[str]:
        """Bu yazının bilinen bütün çevirileri (her motorun belleğindeki; internete gidilmez). Hiçbiri yoksa
        ve learn ise bir kez çevrilir. Oyun sözlüğü bununla, çeviri hizmetinin bir adı ya da terimi TEK BAŞINA nasıl
        çevirdiğini öğrenir (bkz. oyun_sozlugu.py).

        by: düzeltilecek cümleyi çeviren hizmet (bkz. engine_of). O hizmetin karşılığı bellekte yoksa ve
        learn ise ona bir kez sorulur. Örnek: bellekte "Mudtooth"un Google'daki karşılığı
        ("Çamurdiş") vardı, cümleyi Microsoft çevirip "Çamur Dişi" yazdı; karşılık "zaten biliniyor" diye Microsoft'a
        sorulmadı, sözlük adı çeviride bulamadı ("Eski Çamur Dişi.", "Çamur Dişi Güveci" ekranda kaldı). Ayrıca
        başka bir bilgisayarda her şeyi Microsoft çevirdi ve aynı ad doğru geri kondu."""
        text = (text or "").strip()
        if not text:
            return []
        out: list[str] = []
        have = set()
        for eng in ("google", BACKUP_ENGINE, "local"):
            hit = self._lookup((eng, source or "auto", target, text))
            if hit is not None and hit[0]:
                have.add(eng)
                if hit[0] not in out:
                    out.append(hit[0])
        if learn and by is not None and by not in have:
            got = self._learn_rendering(by, text, target, source or "auto")
            if got and got not in out:
                out.append(got)
        if not out and learn:
            try:
                hit = self.translate(text, target, source, persist=True)
            except TranslationError:
                return []
            if hit and hit[0]:
                out.append(hit[0])
        return out

    def remember(self, text: str, target: str, result, source: str = "auto", persist: bool = False) -> None:
        """Parçaları ayrı ayrı çevrilip birleştirilmiş bir yazının çevirisini belleğe yazar: aynı yazı
        yeniden istenince gösterilmiş olan çeviri gelsin (bkz. ScreenWorker._tr_one, büyüyen altyazı). Çevrim içi
        kipte çevrim içi motorun, çevrim dışında (ya da internet yokken) modelin belleğine yazılır: modelin
        çevirisi, internet gelince Google'ınki sanılmasın."""
        text = (text or "").strip()
        if not text or not result or not result[0]:
            return
        online = self._online_engines()
        eng = "local" if self.mode() == "offline" or self._down or not online else online[0]
        self._remember((eng, source or "auto", target, text), (str(result[0]), result[1]), persist)

    def cached(self, text: str, target: str, source: str = "auto") -> tuple[str, str | None] | None:
        """Çeviri önbellekteyse onu döndürür (internete gitmeden); yoksa None."""
        text = (text or "").strip()
        if not text:
            return "", None
        word = self._glossary(text, target, source)
        if word is not None:
            return word
        for eng in self._cache_order(self._order()):
            hit = self._lookup((eng, source or "auto", target, text))
            if hit is not None:
                return hit
            if eng == "google":
                hit = self._from_sentences(text, target, source or "auto")
                if hit is not None:
                    return hit
        return None

    def _from_sentences(self, text: str, target: str, src_key: str) -> tuple[str, str | None] | None:
        """Yazının bütün cümleleri (ayrı ayrı istenmiş olarak) bellekteyse onlardan kurulan çeviri; değilse None.
        Kurulan çeviri yazının kendi kaydı olarak da belleğe konur (diske değil: cümleleri zaten orada)."""
        parts = self._sentence_parts(text)
        if len(parts) < 2:
            return None
        hits = [self._lookup(("google", src_key, target, part)) for part in parts]
        if any(hit is None for hit in hits):
            return None
        result = self._join_sentences(parts, hits)
        self._remember(("google", src_key, target, text), result)
        return result

    @staticmethod
    def _join_sentences(parts: list[str], results: list) -> tuple[str, str | None]:
        """Cümlelerin çevirileri boşlukla birleşir; algılanan dil en uzun cümleninkidir."""
        text = " ".join(r[0].strip() for r in results if r[0] and r[0].strip())
        longest = max(range(len(parts)), key=lambda i: len(parts[i]))
        return text, results[longest][1] or next((r[1] for r in results if r[1]), None)

    def _glossary(self, text: str, target: str, source: str) -> tuple[str, str | None] | None:
        """Yazının tamamı düğme/menü sözlüğündeyse (bkz. sozluk.py) oradaki çevirisi: internete gidilmez."""
        try:
            if not self.cfg.get("translator.glossary", True):
                return None
            default = langs.base_code(self.cfg.get("ocr_language") or "en") or "en"
            hit = sozluk.lookup(text, target, source or "auto", default)
        except Exception:                          # (sözlük yardımcıdır: sorun çıkarsa çeviri her zamanki yoldan)
            log.debug("Sözlüğe bakılamadı", exc_info=True)
            return None
        return None if hit is None else (hit, "en")

    def _cache_order(self, order: list[str]) -> list[str]:
        """Hiçbir şey denenmeden önbelleğinden yanıt verilebilecek motorlar. İnternet kesikken (çevrim içi kipte)
        önce Google'ın (sonra yedek hizmetin) eski çevirisine bakılır: bilgisayardaki modelinkinden iyidir.

        Çevrim dışı kipte de öyle: daha önce internetten çevrilmiş yazı bellekten gelir, model yalnızca yeni
        yazıyı çevirir (translator.offline_use_online_cache; kapatılırsa yalnız modelin çevirisine
        bakılır: iki kipi karşılaştıran, çevirilerini karışmadan görsün)."""
        if order[0] == "local" and self.mode() != "offline":
            return order[1:] + ["local"]
        if order[0] == "local" and self.cfg.get("translator.offline_use_online_cache", True):
            return [eng for eng in order[1:] if eng in ("google", BACKUP_ENGINE)] + ["local"]
        if order[0] == "google" and BACKUP_ENGINE in order:
            # Google sınırlıyken yedek hizmetin çevirdiği yazı, Google dönünce yeniden istenmez: çeviri aynı kalır,
            # Google'a giden istek de azalır (sınırı getiren istek sayısıdır).
            return ["google", BACKUP_ENGINE]
        return order[:1]

    def _lookup(self, key):
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None:
                self._cache.move_to_end(key)
            return hit

    def translate_quick(self, text: str, target: str, source: str = "auto", persist: bool = False,
                        before_model=None) -> tuple[tuple[str, str | None], bool]:
        """Hızlı kip için: ((çeviri, algılanan_kaynak_dil), kesin mi).

        Yazı sözlükte ya da çevrim içi motorun önbelleğindeyse o döner (kesin). Değilse ve bilgisayardaki model
        yüklüyse onun çevirisi döner (KESİN DEĞİL): çağıran bunu hemen gösterir, çevrim içi çeviriyi de ister
        (translate(..., only_online=True)) ve gelince yerine koyar. before_model verilmişse, kesin olmayan sonuç
        döneceği belli olunca, model çalıştırılmadan ÖNCE bir kez çağrılır: çağıran çevrim içi çeviriyi o anda
        (modelle aynı anda) istesin, modelin bitmesini beklemesin. Kip "hızlı" değilse, model yüklü değilse ya da
        internet kesikse olağan çeviri yapılır (kesin). Modelin çevirisi diske yazılmaz: kalıcı olan çevrim içi
        çeviridir, o gelince sonraki sefer doğrudan önbellekten gelir."""
        text = (text or "").strip()
        if not text:
            return ("", None), True
        if not self.fast() or self._down or not self.offline.ready:
            return self.translate(text, target, source, persist), True
        word = self._glossary(text, target, source)
        if word is not None:
            with self._lock:
                self._counts["sözlük"] += 1
            return word, True
        src = source or "auto"
        for eng in self._online_engines():
            key = (eng, src, target, text)
            hit = self._lookup(key)
            if hit is not None:
                with self._lock:
                    self._counts["önbellek"] += 1
                if persist:
                    self._remember(key, hit, True)
                return hit, True
        asked = False
        if before_model is not None:
            try:
                before_model()
                asked = True
            except Exception:
                log.debug("Hızlı kip: çevrim içi çeviri istenemedi", exc_info=True)
        key = ("local", src, target, text)
        hit = self._lookup(key)
        if hit is not None:
            with self._lock:
                self._counts["hızlı: model belleğinden"] += 1
            return hit, False
        started = time.monotonic()
        try:
            result = self.offline.translate(text, target, source)
        except Exception as exc:
            self._note("local", started, failed=True)
            reason = str(exc)
            if reason not in self._quick_warned:      # (model bu dili bilmiyorsa her yazıda yinelenmesin)
                if len(self._quick_warned) < 20:
                    self._quick_warned.add(reason)
                log.warning("Hızlı kip: bilgisayardaki model çeviremedi (%s); çevrim içi çeviri bekleniyor", exc)
            if asked:
                # Çevrim içi çeviri zaten yolda: modelin çevirisi yok, o gelince konur (ikinci bir istek gitmez)
                return ("", None), False
            return self.translate(text, target, source, persist), True
        self._note("local", started)
        with self._lock:
            self._counts["hızlı: önce model"] += 1
        self._remember(key, result, False)
        if persist:
            self._sample("local", text, result[0], started)
        return result, False

    def translate(self, text: str, target: str, source: str = "auto", persist: bool = False,
                  only_online: bool = False) -> tuple[str, str | None]:
        """(çeviri, algılanan_kaynak_dil) döndürür. Hata olursa TranslationError fırlatır.
        persist: çeviri diskteki önbelleğe de yazılsın (ekrandaki oyun yazıları için).
        only_online: yalnızca çevrim içi motorlar denenir (hızlı kipte modelin çevirisinin ardından istenen asıl
        çeviri); olmazsa TranslationError. Art arda olmayınca "internet yok" sayılır (bkz. _online_failed)."""
        text = (text or "").strip()
        if not text:
            return "", None
        word = self._glossary(text, target, source)
        if word is not None:
            with self._lock:
                self._counts["sözlük"] += 1
            return word
        order = self._order()
        if only_online:
            order = [eng for eng in order if eng != "local"]
        for eng in self._cache_order(order):
            key = (eng, source or "auto", target, text)
            hit = self._lookup(key)
            if hit is None and eng == "google":       # bütün cümleleri ayrı ayrı çevrilmiş yazı da bellektedir
                hit = self._from_sentences(text, target, source or "auto")
            if hit is not None:
                with self._lock:
                    self._counts["önbellek"] += 1
                if persist:
                    self._remember(key, hit, True)    # önce persist'siz istenmiş olabilir: artık diske de yazılır
                return hit
        errors = []
        online_failed = False
        google_error = False                      # Google bu yazıyı çeviremedi (sınır dışında bir nedenle)
        backup_tried = False                      # yedek hizmet bu yazı için Google'la birlikte soruldu, o da çeviremedi
        local_waiting = False
        tries = list(enumerate(order))
        while tries:
            pos, eng = tries.pop(0)
            key = (eng, source or "auto", target, text)
            hit = self._lookup(key)
            if hit is not None:
                with self._lock:
                    self._counts["önbellek"] += 1
                if persist:
                    self._remember(key, hit, True)    # önce persist'siz istenmiş olabilir: artık diske de yazılır
                return hit
            if eng == "local":
                # Sırada başka motor varsa model beklenmez (çevrim dışı kip, model yükleniyor: şimdilik çevrim
                # içi); o da olmazsa en sonda model beklenerek bir daha denenir
                last_resort = not tries
                if not self._local_usable(wait=last_resort):
                    if not last_resort and not local_waiting and self.offline.model_dir() is not None:
                        local_waiting = True
                        tries.append((pos, eng))
                    else:
                        errors.append("yerel: model hazır değil")
                    continue
            elif eng == "google" and self._google_held():
                # Google sınır koydu (ya da yanıt vermiyor), bekleme sürüyor: istek gönderilmez, sıradaki motor
                # (yedek hizmet) çevirir
                if self._limited:
                    with self._lock:
                        self._counts["sınırda gönderilmeyen"] += 1
                errors.append("google: bekleniyor")
                online_failed = True
                continue
            elif eng == BACKUP_ENGINE and backup_tried:
                continue                          # (az önce Google'la birlikte soruldu: bir daha beklenmez)
            elif eng == BACKUP_ENGINE and not self._backup_ready():
                errors.append(f"{eng}: bekletiliyor")
                online_failed = True
                continue
            started = time.monotonic()
            try:
                if eng == "local":
                    result = self.offline.translate(text, target, source)
                elif eng == "deepl":
                    result = self._deepl(text, target, source)
                elif eng == "ollama":
                    result = self._ollama(text, target, source)
                elif eng == BACKUP_ENGINE:
                    result = self._microsoft(text, target, source)
                else:
                    # Google gecikirse aynı yazı yedek hizmete de sorulur: çeviren o olabilir
                    winner, result, lost = self._google_first(text, target, source, persist)
                    if winner != eng:
                        if lost is not None:      # Google o sırada hata da verdi (yanıtı hâlâ yoldaysa None)
                            self._note(eng, started, failed=True)
                            errors.append(f"{eng}: {lost}")
                            google_error = not isinstance(lost, RateLimited)
                            if not self._down and (not isinstance(lost, RateLimited) or lost.sent):
                                log.warning("Çeviri motoru %s başarısız: %s", eng, lost)
                        eng = winner
                        key = (eng, source or "auto", target, text)
            except Exception as exc:
                held_back = isinstance(exc, RateLimited) and not exc.sent
                if not held_back:                 # (sınır sürerken gönderilmeyen istek "başarısız" sayılmaz)
                    self._note(eng, started, failed=True)
                errors.append(f"{eng}: {exc}")
                if eng == "local":
                    log.warning("Çevrim dışı çeviri yapılamadı: %s", exc)
                else:
                    online_failed = True
                    google_error = google_error or (eng == "google" and not isinstance(exc, RateLimited))
                    if not self._down and not held_back:   # (kesintide ve sınırda her yazı için yinelenmesin)
                        log.warning("Çeviri motoru %s başarısız: %s", eng, exc)
                    also = getattr(exc, "backup_error", None)
                    if also is not None:          # Google'la birlikte sorulan yedek hizmet de çeviremedi
                        backup_tried = True
                        self._note(BACKUP_ENGINE, started, failed=True)
                        errors.append(f"{BACKUP_ENGINE}: {also}")
                        if not self._down:
                            log.warning("Çeviri motoru %s başarısız: %s", BACKUP_ENGINE, also)
                continue
            self._note(eng, started)
            if eng == "google":
                self._google_answered()
            elif eng == BACKUP_ENGINE and google_error:
                self._google_failed()
            if eng == "local":
                if online_failed and self.mode() == "online":
                    self._online_failed()
                if self.mode() == "online":       # çevrim içi seçiliyken (internet yok) çevrim dışı model çevirdi
                    with self._lock:
                        self._counts["yerele düşen"] += 1
            else:
                if pos == 0 or order[0] != "local":
                    self._online_ok(google=eng == "google")
                if order[0] == "local":
                    with self._lock:
                        self._counts["çevrim içine düşen"] += 1
            self._remember(key, result, persist)
            if persist:
                self._sample(eng, text, result[0], started)
            return result
        if only_online and online_failed and self.offline.ready:
            self._online_failed()                 # (modelin çevirisi ekranda: çevrim içi yine gelmedi)
        raise TranslationError("; ".join(errors))

    def keep_warm(self, want: int | None = None) -> int:
        """Google'a açık `want` bağlantıyı sıcak tutar (canlı çeviri açıkken ara ara çağrılır): açık değilse açar,
        WARM_AFTER_S'den uzun boşta kaldıysa küçük bir istekle yoklar; en uzun bekleyenden başlar. İlk altyazı da,
        bir kutudaki birkaç yeni yazı da el sıkışmayı beklemez. Kaç istek gönderildiğini verir. Önbelleğe yazılmaz;
        hata önemsenmez (asıl çeviri yine dener)."""
        if self.online_engine() != "google" or self.mode() == "offline" or self._down:
            return 0
        if not self.cfg.get("translator.keep_alive", True) or urllib.request.getproxies():
            return 0
        now = time.monotonic()
        if not self._warm_since or now - self._warm_since > self.WARM_ACTIVE_S:
            return 0                              # hiç ya da bir süredir yeni yazı çevrilmedi: boşuna istek gitmesin
        if self._limited or now < self._g_until:
            return self._backup_warm()            # Google sınırlıyken (ya da yanıt vermezken) çeviren yedek hizmettir
        if self._race_after() is not None:
            self._backup_warm()                   # Google gecikince sorulacak hizmetin bağlantısı da hazır dursun
        if self._limit_ok_t and now - self._limit_ok_t < self.LIMIT_QUIET_S:
            return 0                              # Google'ın sınırı yeni kalktı: bir süre boş istek gönderilmez
        want = self.WARM_CONNS if want is None else int(want)
        if not self._warming.acquire(blocking=False):
            return 0                              # bir ısıtma zaten sürüyor
        held: list = []                           # yoklananlar iş bitince birlikte geri konur (aynısı iki kez yoklanmasın)
        try:
            for _ in range(max(0, want - self._conns.warm_count(self.WARM_AFTER_S))):
                with self._lock:
                    self._counts["ısıtma isteği"] += 1
                try:
                    self._google_fetch(self.PING_QUERY, warming=held)
                except Exception as exc:
                    log.debug("Google bağlantısı ısıtılamadı: %s", exc)
                    break
        finally:
            for conn in held:
                self._conns.give(conn)
            self._warming.release()
        return len(held)

    def _backup_warm(self) -> int:
        """Yedek hizmete (Microsoft) açık bir bağlantı hazır tutulur (Google sınırlıyken ve Google
        gecikince ona da sorulacakken): bir süre yazı gelmedikten sonraki ilk altyazı el sıkışmayı beklemesin.
        Yalnızca bağlantı AÇILIR; çeviri isteği gönderilmez (Microsoft'un istek sayısına yazılmaz). Sunucu boş
        bağlantıyı kapatmışsa ilk istek bir kez yenisiyle denenir (bkz. _ms_fetch). Kaç bağlantı açıldığını verir."""
        if not self._backup_ready() or self._ms_conns.warm_count(self.WARM_AFTER_S):
            return 0
        if not self._warming.acquire(blocking=False):
            return 0                              # bir ısıtma zaten sürüyor
        try:
            conn, _open = self._ms_conns.take(fresh=True)
            try:
                conn.connect()
            except Exception as exc:
                self._ms_conns.close(conn)
                log.debug("Microsoft bağlantısı hazırlanamadı: %s", exc)
                return 0
            self._ms_conns.give(conn)
            with self._lock:
                self._counts["yedek bağlantı hazırlığı"] += 1
            return 1
        finally:
            self._warming.release()

    def ping(self) -> None:
        """(Eski ad.) Bir bağlantıyı sıcak tutar."""
        self.keep_warm(1)

    def note_live(self) -> None:
        """Canlı çeviri açıldı (ya da yeni yazı okunmaya başlandı): bağlantılar bir süre (WARM_ACTIVE_S) sıcak
        tutulur ki ilk altyazı el sıkışmayı beklemesin. Kendisi istek göndermez (bkz. keep_warm)."""
        self._warm_since = time.monotonic()

    # --- Google yavaşken yedek hizmetle yarış -------------------------------
    def _race_after(self) -> float | None:
        """Google'ın yanıtı kaç saniye beklendikten sonra aynı yazı yedek hizmete de sorulur? None: sorulmaz (yedek
        hizmet kapalı ya da bekletiliyor, seçili motor Google değil, translator.backup_after_s 0). 0: beklenmeden,
        aynı anda (Google o sırada genel olarak yavaş: son isteklerinin ortalaması RACE_NOW_S'yi geçmiş)."""
        if self.online_engine() != "google" or not self._backup_ready():
            return None
        try:
            after = float(self.cfg.get("translator.backup_after_s", 0.25) or 0.0)
        except (TypeError, ValueError):
            after = 0.0
        if after <= 0:
            return None
        typical = self._typical_s
        if typical is not None and typical >= self.RACE_NOW_S:
            return 0.0
        return after

    def _race_backup(self, text: str, target: str, source: str) -> tuple[str, str | None]:
        """Yarıştaki yedek hizmet isteği; kendi süresi (Google'dan bağımsız) sayaçlara yazılır."""
        started = time.monotonic()
        try:
            result = self._microsoft(text, target, source)
        except Exception as exc:
            reason = type(exc).__name__ + ": " + str(exc)[:80]
            with self._lock:
                self._counts["yarış yedek hata"] += 1
                first = reason not in self._race_warned and len(self._race_warned) < 8
                if first:
                    self._race_warned.add(reason)
            if first:                              # (tanı: her yazıda yinelenmez)
                log.info("Google gecikince sorulan Microsoft yanıt veremedi: %s", exc)
            raise
        with self._lock:
            self._counts["yarış yedek yanıt"] += 1
            self._counts["yarış yedek ms"] += (time.monotonic() - started) * 1000.0
        return result

    def _google_first(self, text: str, target: str, source: str,
                      persist: bool) -> tuple[str, tuple[str, str | None], BaseException | None]:
        """Yazıyı Google'a sorar; yanıt gecikirse (bkz. _race_after) yedek hizmete de sorar ve hangisi önce çeviri
        verirse onu alır: (çeviren motor, sonuç, Google'ın o ana kadar verdiği hata ya da None).

        İkisi aynı anda bittiyse Google'ınki alınır. Kaybedenin sonucu kullanılmaz (belleğe de yazılmaz: aynı yazı
        yeniden istenince gösterilmiş olan çeviri gelsin). Kaybeden Google ise isteği arka planda biter: yanıt
        verdiyse / veremediyse sayaçlarına işlenir (bkz. _google_answered, _google_failed), süresi olağan süre
        ortalamasına girer. İkisi de çeviremezse Google'ın hatası fırlatılır; yedek hizmetinki hatanın
        backup_error özelliğindedir (çağıran yedek hizmeti bu yazı için bir daha denemez)."""
        after = self._race_after()
        if after is None:
            return "google", self._google(text, target, source, persist=persist), None
        with self._lock:
            if self._race_pool is None:
                self._race_pool = concurrent.futures.ThreadPoolExecutor(max_workers=self.RACE_THREADS,
                                                                        thread_name_prefix="ceviri-yaris")
            pool = self._race_pool
        began = time.monotonic()
        try:
            first = pool.submit(self._google, text, target, source, persist)
        except RuntimeError:                      # program kapanıyor (havuz kapandı)
            return "google", self._google(text, target, source, persist=persist), None
        if after > 0:
            done, _pending = concurrent.futures.wait([first], timeout=after)
            if done:
                return "google", first.result(), None      # (hata verdiyse olduğu gibi çıkar: sıradaki motor denenir)
        try:
            second = pool.submit(self._race_backup, text, target, source)
        except RuntimeError:
            return "google", first.result(), None
        with self._lock:
            self._counts["yarış"] += 1
            self._counts["yarış: beklemeden"] += after <= 0
        failed: dict = {}
        pending = {first, second}
        while pending:
            done, pending = concurrent.futures.wait(pending, return_when=concurrent.futures.FIRST_COMPLETED)
            for fut in sorted(done, key=lambda f: f is not first):     # ikisi birden bittiyse önce Google
                try:
                    result = fut.result()
                except Exception as exc:
                    failed[fut] = exc
                    continue
                if fut is first:
                    with self._lock:
                        self._counts["yarışı Google kazandı"] += 1
                    return "google", result, None
                with self._lock:
                    self._counts["yarışı yedek kazandı"] += 1
                if first not in failed and first in pending:
                    first.add_done_callback(lambda f, t0=began: self._late_google(f, t0))
                return BACKUP_ENGINE, result, failed.get(first)
        error = failed[first]
        try:
            error.backup_error = failed[second]
        except Exception:                         # (özellik eklenemeyen hata türü: yedek hizmet yine de denenmez)
            log.debug("Yedek hizmetin hatası eklenemedi", exc_info=True)
        raise error

    def _late_google(self, fut, began: float) -> None:
        """Yarışı kaybeden Google isteği bitti: yanıt verdiyse geç gelen yanıtın süresi sayaçlara yazılır, yanıt
        vermediyse (sınır değil: zaman aşımı, hata) "Google çeviremedi, yedek hizmet çevirdi" sayılır."""
        try:
            fut.result()
        except RateLimited:
            return                                # (sınır kaydı isteğin içinde tutuldu, bkz. _limit_hit)
        except Exception:
            self._google_failed()
            return
        with self._lock:
            self._counts["yarış google geç"] += 1
            self._counts["yarış google geç ms"] += (time.monotonic() - began) * 1000.0
        self._google_answered()

    # --- motorlar -------------------------------------------------------------
    def _google(self, text: str, target: str, source: str, persist: bool = False) -> tuple[str, str | None]:
        tl = langs.to_google(target)
        sl = langs.to_google(source) if source and source != "auto" else "auto"
        parts = self._sentence_parts(text)
        if len(parts) >= 2:
            result = self._google_sentences(parts, sl, tl, source or "auto", target, persist)
            if result is not None:
                return result                      # (None: şu an çok istek yolda; yazı tek istekle çevrilir)
        outs = []
        detected = None
        for chunk in split_for_request(text):
            out, det = self._google_one(chunk, sl, tl)
            outs.append(out)
            detected = detected or det
        return "\n".join(outs).strip(), detected

    def _google_one(self, chunk: str, sl: str, tl: str) -> tuple[str, str | None]:
        """Tek istek: (çeviri, algılanan dil). Çevrilmeden gelen cümle varsa bir daha istenir (bkz. _google_fill)."""
        params = urllib.parse.urlencode({"client": "gtx", "sl": sl, "tl": tl, "dt": "t", "q": chunk})
        started = time.monotonic()
        data = json.loads(self._google_get(params, len(chunk)).decode("utf-8"))
        self._warm_since = time.monotonic()        # Google'dan çeviri alındı: bağlantılar bir süre sıcak tutulur
        self._note_length(len(chunk), time.monotonic() - started)
        out, det = parse_google_response(data)
        if (det or sl) != tl:
            try:
                out = self._google_fill(data, out, sl, tl)
            except Exception:                      # (asıl çeviri elde: düzeltme denemesi onu bozmasın)
                log.debug("Çevrilmeden gelen cümleler yeniden istenemedi", exc_info=True)
        return out, det

    def _note_length(self, chars: int, seconds: float) -> None:
        """Tanı: isteğin süresi, yazının uzunluğuna göre (rapora yazılır; yazının kendisi yazılmaz). Google'ın
        süresinin uzunlukla ne kadar arttığını (cümle cümle istemenin kazancını) sonraki denemede buradan görürüz."""
        ms = seconds * 1000.0
        label = length_bucket(chars)
        with self._lock:
            self._counts[f"uzunluk {label} istek"] += 1
            self._counts[f"uzunluk {label} ms"] += ms
            w = self.TYPICAL_WEIGHT
            self._typical_s = seconds if self._typical_s is None else (1 - w) * self._typical_s + w * seconds
        if seconds >= self.SLOW_LOG_S:
            log.info("Yavaş çeviri isteği: %d ms, %d harf", ms, chars)

    def _sentence_parts(self, text: str) -> list[str]:
        """Yazı Google'a cümle cümle mi istenecek? En az iki cümlelik, tek paragraf, yeterince uzun yazı: cümleleri;
        değilse yazının kendisi (tek istek, eskisi gibi)."""
        if (len(text) < self.SPLIT_MIN_CHARS or "\n" in text
                or not self.cfg.get("translator.split_sentences", False)):
            return [text]
        try:
            parts = sentence_groups(text, self.SPLIT_PART_MIN, self.SPLIT_MAX_PARTS)
        except Exception:
            log.debug("Yazı cümlelere bölünemedi", exc_info=True)
            return [text]
        return parts if len(parts) >= 2 else [text]

    def _google_sentences(self, parts: list[str], sl: str, tl: str, src_key: str, target: str,
                          persist: bool) -> tuple[str, str | None] | None:
        """Birkaç cümlelik yazı: her cümle ayrı istekle, AYNI ANDA istenir; daha önce çevrilmiş cümle bellekten gelir.

        Ölçüm (rapor ve günlük): Google'ın yanıt süresi yazı uzadıkça artıyordu (iki sözcük 93 ms,
        beş sözcük 313 ms, on bir sözcük 485-594 ms, yirmi dört sözcüklük iki cümle 938 ms); bilgisayardaki model
        aynı açıklamayı 500 ms'de çeviriyordu. Cümleler ayrı ayrı istenince süre en uzun cümleninki kadardır; eşya
        açıklamalarının yinelenen cümlesi ("Lasts 60 minutes and will stay in effect after death.") ilk eşyadan
        sonra hiç istenmez, altyazının iki-üç cümlesi aynı anda gelir; ekran okuma bir cümlede bir harfi yanlış
        okuduysa yalnız o cümle yeniden istenir. Cümlelerin çevirisi boşlukla birleştirilir; algılanan dil en uzun
        cümleninkidir. Bir cümle gelmezse hata verilir (gelenler bellekte kalır). Bedeli: cümleler birbirinin
        bağlamını görmez (zamir ya da sen/siz seçimi cümleden cümleye değişebilir); translator.split_sentences
        false yapılınca yazı eskisi gibi tek istekle çevrilir.

        SONUÇ: KAZANDIRMADI. Cümle cümle istenen 12 yazı (ortalama 154 harf)
        ortalama 798 ms sürdü; tek istekle giden 121+ harflik 7 yazı 788 ms. Google'ın süresi o oturumda uzunluğa
        değil sunucunun o anki yüküne bağlıydı (61-120 harf 651 ms, 26-60 harf 648 ms); dört parçalık bir yazıda
        parçalar 437/437/452/906 ms sürdü, yani yazı EN YAVAŞ parçayı bekledi. İstek sayısı da arttı (12 yazı için
        28 istek). Bu yüzden varsayılan KAPALI (translator.split_sentences: false); kod,
        Google hızlıyken yeniden denemek isteyen için duruyor.

        Aynı anda yolda olabilecek ek istek sayısı sınırlıdır (SENTENCE_THREADS): ekran bir anda birçok uzun yazıyla
        dolarsa (bilgi sayfası) hepsi dörder istek açıp birbirini bekletmesin, sıcak bağlantılar yetmeyip yeniden
        el sıkışılmasın, Google'a istek yağmasın. Yer yoksa None döner: yazı eskisi gibi tek istekle çevrilir."""
        results: list = [None] * len(parts)
        todo = []
        for i, sentence in enumerate(parts):
            hit = self._lookup(("google", src_key, target, sentence))
            if hit is not None:
                results[i] = hit
            else:
                todo.append(i)
        chars = sum(len(part) for part in parts) + len(parts) - 1
        if len(todo) == len(parts) and chars < self.SPLIT_NOVEL_MIN:
            # Hiçbir cümlesi bilinmeyen orta boy yazı (iki kısa cümlelik altyazı) tek istekle gider: bir
            # kaydında 20-60 harflik yeni yazıların süresi uzunluğa bağlı değildi (95-594 ms, dağınık); iki isteğin
            # YAVAŞ olanını beklemek tek isteği beklemekten uzun sürebilir. Uzun yazılar belirgin yavaştı (80+ harf:
            # 360-1032 ms): orada bölmek kazandırır. Bir cümlesi bellekte olan yazıda ise istek hep kısalır.
            return None
        slots = 0
        while slots < len(todo) - 1 and self._sent_slots.acquire(blocking=False):
            slots += 1
        if slots < len(todo) - 1:
            for _ in range(slots):
                self._sent_slots.release()
            with self._lock:
                self._counts["cümle: yoğun, tek istek"] += 1
            return None
        with self._lock:
            self._counts["cümlelere bölünen"] += 1
            self._counts["cümle bellekten"] += len(parts) - len(todo)
            self._counts["cümle isteği"] += len(todo)
        began = time.monotonic()
        if todo:
            futures = {}
            if len(todo) > 1:
                pool = self._sentence_pool()
                for i in todo[1:]:                 # (ilki bu iş parçacığında: bir iş parçacığı boşa beklemesin)
                    try:
                        futures[i] = pool.submit(self._sentence_job, parts[i], sl, tl)
                    except RuntimeError:           # program kapanıyor (havuz kapandı): kalanlar sırayla
                        self._sent_slots.release()
            error: Exception | None = None
            for i in todo:
                try:
                    results[i] = futures[i].result() if i in futures else self._google_one(parts[i], sl, tl)
                except Exception as exc:           # ötekiler yine alınır ve bellekte kalır
                    error = error or exc
                else:
                    self._remember(("google", src_key, target, parts[i]), results[i], persist)
            if error is not None:
                raise error
            with self._lock:                      # tanı: cümle cümle istenen yazıların toplam süresi ve uzunluğu
                self._counts["cümleli yazı"] += 1
                self._counts["cümleli yazı ms"] += (time.monotonic() - began) * 1000.0
                self._counts["cümleli yazı harf"] += chars
        return self._join_sentences(parts, results)

    def _sentence_job(self, sentence: str, sl: str, tl: str) -> tuple[str, str | None]:
        """Havuzdaki cümle isteği; bitince (hata verse de) aldığı yeri bırakır."""
        try:
            return self._google_one(sentence, sl, tl)
        finally:
            self._sent_slots.release()

    def _sentence_pool(self) -> concurrent.futures.ThreadPoolExecutor:
        with self._lock:
            if self._sent_pool is None:
                self._sent_pool = concurrent.futures.ThreadPoolExecutor(max_workers=self.SENTENCE_THREADS,
                                                                        thread_name_prefix="ceviri-cumle")
            return self._sent_pool

    GOOGLE_REDO = 2         # bir yazıda çevrilmeden gelen en çok bu kadar cümle yeniden istenir

    def _google_fill(self, data, out: str, sl: str, tl: str) -> str:
        """Google'ın çevirmeden geri verdiği cümleleri bir daha ister: önce kaynak dili açıkça vererek (ekran okuma
        dili), olmazsa cümle ortasındaki büyük harfli terimleri küçülterek. Yine çevrilmezse olduğu gibi kalır."""
        parts = google_parts(data)
        todo = [i for i, (tr, orig) in enumerate(parts) if looks_untranslated(tr, orig)]
        if not todo:
            return out
        src = langs.to_google(langs.base_code(self.cfg.get("ocr_language") or "en") or "en")
        if src == tl:
            return out
        pieces = [tr for tr, _orig in parts]
        fixed = 0
        for i in todo[:self.GOOGLE_REDO]:
            orig = parts[i][1]
            tries = [(src, orig)] if sl == "auto" else []
            soft = soften_title_words(orig)
            if soft != orig:
                tries.append((src if sl == "auto" else sl, soft))
            for lang, query in tries:
                try:
                    params = urllib.parse.urlencode({"client": "gtx", "sl": lang, "tl": tl, "dt": "t", "q": query})
                    again, _det = parse_google_response(
                        json.loads(self._google_get(params, len(query)).decode("utf-8")))
                except Exception as exc:           # (asıl çeviri elde: bu deneme olmadıysa olduğu gibi kalır)
                    log.debug("Çevrilmeden gelen cümle yeniden istenemedi: %s", exc)
                    break
                if again.strip() and " ".join(again.split()).lower() != " ".join(query.split()).lower():
                    tail = pieces[i][len(pieces[i].rstrip()):]       # (parçanın sonundaki boşluk korunur)
                    pieces[i] = again.strip() + tail
                    fixed += 1
                    break
        with self._lock:
            self._counts["yeniden istenen"] += len(todo[:self.GOOGLE_REDO])
            self._counts["yeniden çevrilen"] += fixed
        return "".join(pieces) if fixed else out

    def _online_deadline(self, backup: bool = False) -> float | None:
        """Yazıyı sırada çevirebilecek başka biri varsa çevrim içi hizmetin yanıtı en çok bu kadar beklenir (sn);
        yoksa sınır yok. Google'ın ardında yedek hizmet ya da çevrim dışı model, yedek hizmetin (backup=True)
        ardında yalnızca çevrim dışı model vardır."""
        if not self._fallback_possible() and (backup or not self._backup_ready()):
            return None
        try:
            limit = float(self.cfg.get("translator.online_timeout_s", 2.5) or 0.0)
        except (TypeError, ValueError):
            limit = 0.0
        return limit if limit > 0 else None

    def _hedge_delay(self, chars: int = 0) -> float:
        """Yanıtı gelmeyen istek kaç saniye sonra bir daha gönderilir (0: gönderilmez).

        Yineleme, BAĞLANTIDA takılan isteği kurtarır: Google'ın olağan süresi 0,1-0,2 sn iken arada bir istek 1-2 sn
        sürüyordu. Google'ın KENDİSİ yavaşken işe yaramaz: yinelenen istek, yeni bir
        bağlantıdan gitse bile, asıl istekle AYNI anda döner (sunucu yanıtı o anda hazırlar). Kısa yazının süresi de
        uzununkine yakındı (1-25 harf ortalama 350 ms, 26-120 harf ~650 ms): "uzunluğa göre bekleme" tutmadı.
        Bu yüzden: en erken translator.hedge_after_s (0,6 sn) sonra; son isteklerin ortalaması yüksekse (Google o
        sırada yavaşsa) onun HEDGE_SLOW_FACTOR katı kadar sonra, en çok HEDGE_SLOW_MAX_S. chars kullanılmıyor."""
        try:
            base = float(self.cfg.get("translator.hedge_after_s", 0.6) or 0.0)
        except (TypeError, ValueError):
            base = 0.0
        if base <= 0:
            return 0.0
        typical = self._typical_s
        if typical is None:
            return base
        return max(base, min(self.HEDGE_SLOW_MAX_S, self.HEDGE_SLOW_FACTOR * typical))

    def _google_get(self, query: str, chars: int = 0) -> bytes:
        """Google'a istek; yanıt gecikirse (bkz. _hedge_delay: 0,6 sn, Google yavaşken daha geç) aynı istek başka
        bir bağlantıdan bir daha gönderilir, hangisi önce gelirse o alınır. Günlükler: isteklerin ortalaması
        0,1-0,2 sn ama her yarım dakikada biri 1-2 sn sürüyordu; o yazının şeridi o kadar geç geliyordu.
        (translator.hedge_after_s 0: tek istek, eski davranış.) chars: çevrilen yazının harf sayısı.
        Çevrim dışı model hazırsa yanıt en çok translator.online_timeout_s (2,5 sn) beklenir; gelmezse hata verilir
        ve yazı çevrim dışı çevrilir (bağlantı kopukken her yazı 10 sn beklemesin)."""
        wait = self._hedge_delay(chars)
        deadline = self._online_deadline()
        if wait <= 0 and deadline is None:
            return self._google_fetch(query)
        with self._lock:
            if self._hedge_pool is None:
                self._hedge_pool = concurrent.futures.ThreadPoolExecutor(max_workers=self.HEDGE_THREADS,
                                                                         thread_name_prefix="ceviri-istek")
            pool = self._hedge_pool
        started = time.monotonic()
        try:
            pending = {pool.submit(self._google_fetch, query)}
        except RuntimeError:                  # program kapanıyor (havuz kapandı)
            return self._google_fetch(query)
        hedge_at = started + wait if wait > 0 else None
        error: BaseException | None = None
        while pending:
            now = time.monotonic()
            limits = [t - now for t in (hedge_at, started + deadline if deadline is not None else None)
                      if t is not None]
            done, pending = concurrent.futures.wait(pending, timeout=max(0.0, min(limits)) if limits else None,
                                                    return_when=concurrent.futures.FIRST_COMPLETED)
            for fut in done:
                try:
                    return fut.result()
                except Exception as exc:      # biri olmadıysa öteki beklenir
                    error = error or exc
            if not pending:
                break
            now = time.monotonic()
            if deadline is not None and now - started >= deadline:
                # Yanıtsız istekler havuzun iş parçacıklarını (bağlantı zaman aşımına kadar, ~10-30 sn) tutar:
                # havuz bırakılır, sonraki istek yenisini açar (internet gelince eski isteklerin arkasında
                # sıra beklenmesin, "internet yok" yeniden denmesin)
                self._drop_pool(pool)
                raise TranslationError(f"Google {deadline:.1f} sn içinde yanıt vermedi")
            if hedge_at is not None and now >= hedge_at:
                hedge_at = None
                try:
                    pending.add(pool.submit(self._google_fetch, query))
                    self.hedged += 1
                except RuntimeError:
                    pass
        raise error if error is not None else TranslationError("Google yanıt vermedi")

    def _drop_pool(self, pool) -> None:
        with self._lock:
            if self._hedge_pool is pool:
                self._hedge_pool = None
        try:
            pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            log.debug("İstek havuzu kapatılamadı", exc_info=True)

    def close(self) -> None:
        """Program kapanırken: bekleyen istekler bırakılır, önbellek diske yazılır."""
        with self._lock:
            pool, self._hedge_pool = self._hedge_pool, None
            sentences, self._sent_pool = self._sent_pool, None
            backup, self._ms_pool = self._ms_pool, None
            race, self._race_pool = self._race_pool, None
            render, self._render_pool = self._render_pool, None
        for old in (race, sentences, pool, backup, render):
            if old is not None:
                old.shutdown(wait=False, cancel_futures=True)
        try:
            self.offline.unload()
        except Exception:
            log.debug("Çevrim dışı model kapatılamadı", exc_info=True)
        self._conns.close_all()
        self._ms_conns.close_all()
        self.flush()

    def _google_fetch(self, query: str, warming: list | None = None) -> bytes:
        """Google'a tek istek, açık duran bağlantılardan en sıcağıyla (bkz. WarmPool): her çeviride yeniden el
        sıkışılmaz. Açık sanılan bağlantı kopuk çıkarsa bir kez yenisiyle denenir. Vekil sunucu (proxy) ayarlıysa ya
        da bağlantı kurulamazsa her seferki yola döner.
        warming: ısıtma isteği: soğumuş (yoksa yeni) bir bağlantıdan gider, bağlantı havuza değil bu listeye konur."""
        trial = self._limit_gate()                 # (Google sınır koyduysa bekleme süresince istek gönderilmez)
        if self.cfg.get("translator.keep_alive", True) and not urllib.request.getproxies():
            pool = self._conns
            began = time.monotonic()
            for attempt in range(2):
                conn, was_open = pool.take(fresh=attempt > 0, cold_s=None if warming is None else self.WARM_AFTER_S)
                try:
                    conn.request("GET", f"{GOOGLE_PATH}?{query}", headers={"User-Agent": USER_AGENT})
                    resp = conn.getresponse()
                    body = resp.read()
                except Exception as exc:   # sunucu bağlantıyı kapatmış olabilir: bir kez yeniden bağlan
                    pool.close(conn)
                    if was_open:
                        with pool._lock:
                            pool.stale += 1
                    log.debug("Google bağlantısı yenileniyor (%s)", exc)
                    continue
                if resp.status != 200 or resp.will_close:
                    pool.close(conn)
                elif warming is not None:
                    warming.append(conn)
                else:
                    pool.give(conn)
                if resp.status != 200:
                    if is_rate_limit(resp.status, _header(resp, "Location")):
                        retry = parse_retry_after(_header(resp, "Retry-After"))
                        self._limit_hit(began, retry, resp.status)
                        raise RateLimited(f"Google HTTP {resp.status} (çok fazla istek)", retry)
                    raise TranslationError(f"Google HTTP {resp.status}")
                if trial:
                    self._online_ok(trial=True)   # deneme isteği yanıt aldı: sınır kalkmış
                took = time.monotonic() - began
                if warming is None and took >= self.SLOW_LOG_S:
                    # Tanı: yavaş istek hangi yoldan gitti? (Yazının kendisi günlüğe yazılmaz.)
                    log.info("Yavaş Google isteği: %d ms (%s bağlantı%s)", int(took * 1000),
                             "açık" if was_open else "yeni", ", kopuk çıktı, yenisiyle yinelendi" if attempt else "")
                return body
        began = time.monotonic()
        req = urllib.request.Request(f"{GOOGLE_URL}?{query}", headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = resp.read()
        except urllib.error.HTTPError as exc:
            if is_rate_limit(exc.code, _header(exc.headers, "Location")):
                retry = parse_retry_after(_header(exc.headers, "Retry-After"))
                self._limit_hit(began, retry, exc.code)
                raise RateLimited(f"Google HTTP {exc.code} (çok fazla istek)", retry) from exc
            raise
        if trial:
            self._online_ok(trial=True)
        return body

    def _deepl(self, text: str, target: str, source: str) -> tuple[str, str | None]:
        key = (self.cfg.get("translator.deepl_api_key") or "").strip()
        if not key:
            raise TranslationError("DeepL anahtarı girilmemiş")
        host = "api-free.deepl.com" if key.endswith(":fx") else "api.deepl.com"
        fields = [("text", text), ("target_lang", langs.to_deepl_target(target))]
        if source and source != "auto":
            fields.append(("source_lang", langs.to_deepl_source(source)))
        req = urllib.request.Request(
            f"https://{host}/v2/translate",
            data=urllib.parse.urlencode(fields).encode("utf-8"),
            headers={
                "Authorization": f"DeepL-Auth-Key {key}",
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "OyunCevirmeni/1.0",
            },
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        item = data["translations"][0]
        det = (item.get("detected_source_language") or "").lower() or None
        return item["text"].strip(), det

    def _ollama(self, text: str, target: str, source: str) -> tuple[str, str | None]:
        url = (self.cfg.get("translator.ollama_url") or "http://127.0.0.1:11434").rstrip("/") + "/api/generate"
        model = self.cfg.get("translator.ollama_model") or "qwen2.5:7b"
        prompt = (
            "You translate on-screen text from video games (subtitles, dialogue, menus, item descriptions). "
            f"Translate the text below into {langs.en_name(target)}. Keep it short and natural, "
            "keep names, numbers and gaming terms. Output only the translation, nothing else.\n\n"
            f"Text:\n{text}"
        )
        body = json.dumps({"model": model, "prompt": prompt, "stream": False,
                           "options": {"temperature": 0.2}}).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        out = (data.get("response") or "").strip()
        if not out:
            raise TranslationError("Ollama boş yanıt verdi")
        return out, None
