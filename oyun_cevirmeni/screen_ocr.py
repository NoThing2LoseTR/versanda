"""Ekran yazısı: ekran görüntüsü (mss) + Windows OCR + çeviri."""
from __future__ import annotations

import asyncio
import collections
import difflib
import functools
import itertools
import logging
import pathlib
import queue
import re
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import numpy as np

from . import ad_bul, egiklik, kayit, onde, oyun_sozlugu, satir_bul, satir_oku, sozcukler, sozluk, winutil, yakala_wgc
from .config import ignored_regions
from .translator import Translator

log = logging.getLogger(__name__)

_LETTER = re.compile(r"[^\W\d_]", re.UNICODE)


@dataclass
class OcrLine:
    text: str
    x: float
    y: float
    w: float
    h: float
    core: float = 0.0   # yazı boyu (büyük harf yüksekliği), sözcük kutularından; 0: bilinmiyor (bkz. _core_height)
    dot: bool = False   # sondaki noktayı yalnızca satır okuyucu okudu, Windows okumadı (bkz. _reader_dot)


def _reader_dot(win: str, text: str) -> bool:
    """Satırın (text) sonundaki TEK nokta yalnızca satır okuyucudan mı geldi: Windows aynı satırı (win)
    noktasız, başka bir noktalama da olmadan mı okudu?

    Satır okuyucu, kırpıntının sağ kenarına göre satırın sonuna nokta ekleyebiliyor (bkz. sozcukler.stray_line_period).
    Eldeki 3880 tanı kaydında 385 kez eklemiş: 273'ü öbeğin son satırı, 69'unun alt satırı büyük harfle başlıyor
    (gerçek cümle sonu), 7'sinin alt satırı küçük harfle. Alt satır "o", "u" gibi büyüğü küçüğüyle aynı biçimli bir
    harfle başlıyorsa eski kural noktaya dokunmuyordu ("o orada 'O' da olabilir"); iki okuyucu nokta konusunda
    anlaşamıyorsa nokta atılır (bkz. join_lines)."""
    t, w = (text or "").rstrip(), (win or "").rstrip()
    return len(t) > 2 and t.endswith(".") and not t.endswith("..") and bool(w) and w[-1] not in ".!?…,;:"


def join_lines(lines: list[OcrLine]) -> str:
    out = ""
    dot = False                         # bir önceki satırın sonundaki nokta yalnızca satır okuyucudan mı
    for ln in lines:
        t = (ln.text or "").strip()
        if not t:
            continue
        if not out:
            out = t
        elif out.endswith("-") and not out.endswith(" -") and len(out) > 1 and out[-2].isalpha():
            out = out[:-1] + t  # satır sonu tirelemesi
        elif sozcukler.stray_line_period(out, t, reader_only=dot):
            out = out[:-1] + " " + t    # satır sonuna fazladan okunan nokta: cümle alt satırda sürüyor
        else:
            out += " " + t
        dot = bool(ln.dot)
    return out


_DOTS = re.compile(r"^[oO0°•●○◦·.*]{3,}$")                     # nitelik noktaları: "ooooooooo", "00000000"
_ING = re.compile(r"\b([A-Z]{3,})INC\b")                         # BLEEDINC → BLEEDING (OCR G'yi C okuyor)
_SECS = re.compile(r"\b(for|over|in|lasting|lasts|last|after|every|within|takes|than|Lasts|Last|Over|Every|After|"
                   r"Within)\s+([IlO0-9]{1,3})([sS])\b")
# ↑ over IOS → over 10s, "Debuff lasts IOS after" → "lasts 10s after", "Mist. Lasts 15S" → "Lasts 15s"
_LASTS_9 = re.compile(r"\b([Ll]asts?|[Ll]asting)\s+(\d{1,2})9(?=[.,;]|$)")
# ↑ kalın "s" bazen "9" okunuyor: "Lasts 609." → "Lasts 60s." (çevirisi "609 sürer" çıkıyordu)


_DIGIT_O = re.compile(r"\b(\d+)[Oo](\d*)(?=(?:[smhx%]|sec|min)?(?:$|[\s.,;:)!?]))")
_PERCENT_96 = re.compile(r"\b(by|to|of|up to|for|[+-])\s+(\d{1,3})96(?=$|[\s.,;:)!?])", re.IGNORECASE)
_PERCENT_96_AFTER = re.compile(r"\b(\d{1,3})96(?=\s+(?:additional|more|less|extra|increased|reduced|bonus|chance|"
                               r"faster|slower|reduction|increase|of)\b)", re.IGNORECASE)
_BY_ONE = re.compile(r"\bby[lI|](?=\s)")
_WORD_NUM = re.compile(r"\b(for|by|over|lasts?|lasting|to|of|and|every|in|after|deals|dealing|than|with|at|per|within)"
                       r"(\d)", re.IGNORECASE)                    # "for30s" → "for 30s", "by15%" → "by 15%"
_PCT_WORD = re.compile(r"(\d%)(?=[^\W\d_])")                      # "15%and" → "15% and"
_L_APOS = re.compile(r"\bl(['’](?:m|ll|ve|d)\b)")                  # "l'm happy" → "I'm happy" (I/l karışıyor)


_DOT1 = re.compile(r"^[oO0°•●○◦·*]$")
_OOO = re.compile(r"^\w?[oO0]{5,}$")                            # "sooooooo": nitelik noktaları


def _drop_dots(words: list[str]) -> list[str]:
    """Nitelik noktalarını ("o O O O", "ooooooo", "sooooooo") atar: tek tek okunan noktalar en az üç tane yan yana."""
    out, run = [], []
    for w in words:
        if _DOT1.match(w):
            run.append(w)
            continue
        if len(run) < 3:
            out.extend(run)
        run = []
        if not (_DOTS.match(w) or _OOO.match(w)):
            out.append(w)
    if len(run) < 3:
        out.extend(run)
    return out


def clean_ocr_text(text: str) -> str:
    """OCR'ın oyun arayüzündeki sık yanlışlarını düzeltir; nokta/daire dizilerini atar."""
    t = " ".join(_drop_dots((text or "").split()))
    t = _ING.sub(lambda m: m.group(1) + "ING", t)
    # Windows OCR kalın "%" işaretini "96" okuyor ("by 5096", "by 1596"): "by 50%"; kalın "1"i önündeki sözcüğe
    # yapıştırıyor ("byl Level"): "by 1 Level"
    t = _PERCENT_96.sub(lambda m: f"{m.group(1)} {m.group(2)}%", t)
    t = _PERCENT_96_AFTER.sub(lambda m: f"{m.group(1)}%", t)          # "receive 1096 additional" -> "10% additional"
    t = _PCT_WORD.sub(r"\1 ", _WORD_NUM.sub(r"\1 \2", t))            # sayıya yapışmış sözcük (satır okuyucu model)
    t = _DIGIT_O.sub(lambda m: f"{m.group(1)}0{m.group(2)}", t)       # "1Om" -> "10m", "1O0" -> "100"
    t = _BY_ONE.sub("by 1", t)
    t = _L_APOS.sub(r"I\1", t)

    def seconds(m):
        num = m.group(2).replace("I", "1").replace("l", "1").replace("O", "0")
        return f"{m.group(1)} {num}s" if num.isdigit() else m.group(0)
    t = _LASTS_9.sub(lambda m: f"{m.group(1)} {m.group(2)}s", t)
    t = _SECS.sub(seconds, t)
    # Eşya adının ya da tuş ipucunun satırına yapışmış fiyat ("ooø Strong Drink", "RMB Inspect 500@"): ad tek başına
    # kalır. Cümlenin içindeki fiyata ("…and costs 500 @") dokunulmaz: yalnızca en çok üç sözcüklük kısa yazıda.
    for pattern in (_PRICE_LEAD, _PRICE_TAIL):
        rest = pattern.sub("", t)
        if rest != t and 1 <= len(rest.split()) <= 3:
            t = rest
    return t


_UNIT_S = re.compile(r"(?<![\w.,])(?<![Tt]he )(\d+(?:[.,]\d+)?)s(?![\w'’])")
_UNIT_M = re.compile(r"\b(lasts?|lasting|for|every|after)(\s+)(\d+(?:[.,]\d+)?)m(?![\w'’])", re.IGNORECASE)


def spell_out_units(text: str) -> str:
    """Çeviriye gitmeden önce süre kısaltmalarını açar: "Lasts 60s." → "Lasts 60 seconds.", "Lasts 10m" →
    "Lasts 10 minutes". Google "60s"i yıllar sanıyor ("60'lar sürer"), "2m"yi metre ("2 m'de bir"). Uzaklık olan
    "4m radius" değişmez (süre bildiren bir sözcüğün ardından gelmiyor)."""
    def secs(m):
        return f"{m.group(1)} {'second' if m.group(1) == '1' else 'seconds'}"

    def mins(m):
        return f"{m.group(1)}{m.group(2)}{m.group(3)} {'minute' if m.group(3) == '1' else 'minutes'}"
    return _UNIT_M.sub(mins, _UNIT_S.sub(secs, text or ""))


def _caps_label(text: str) -> bool:
    """Yalnızca büyük harften oluşan etiket mi (ör. eşya kutusunun yarısını kapattığı "MATERI(ALS)", "QUES(T)")?"""
    t = (text or "").strip()
    letters = _LETTER.findall(t)
    return len(letters) >= 2 and all(ch.isupper() for ch in letters) and not any(ch.isdigit() for ch in t)


def _label_then_sentence(left_text: str, left_h: float, right_text: str, gap: float) -> bool:
    """Büyük harfli bir etiketin hemen yanından küçük harfle başlayan cümle mi geçiyor? (Remnant 2: kutunun
    kenarında kalan "MATERI" ile açıklamanın "deals an additional..." satırı.) Cümle içindeki büyük harfli sözcük
    ("BLEEDING, which") normal sözcük aralığındadır; etiketle cümle arası etiketin boyundan geniştir."""
    return _caps_label(left_text) and (right_text or "").strip()[:1].islower() and gap > max(left_h, 1.0)


_BEFORE_NUMBER = {"by", "to", "of", "for", "with", "over", "per", "and", "up", "at", "every", "deals", "dealing",
                  "deal", "lasts", "last", "regenerates", "regenerate", "restores", "restore", "grants", "grant",
                  "increases", "increase", "reduces", "reduce", "adds", "add", "gains", "gain", "heals", "heal",
                  "costs", "cost", "takes", "+", "-", "x"}


def _missing_number_between(left: str, right: str) -> bool:
    """Aradaki boşlukta okunamamış bir sayı ("1", "50%") olabilir mi: sol parça sayıdan önce gelen bir sözcükle
    bitiyor ("by", "Regenerates") ya da sağ parça noktalamayla başlıyor (". Lasts") ya da iki yan da birkaç
    sözcüklük cümle parçası. Alt çubuktaki "F QuickSlot" … "Inspect" gibi kısa ipuçları birleşmez."""
    lt, rt = (left or "").strip(), (right or "").strip()
    if not lt or not rt or lt[-1] in ".!?:;" or len(_LETTER.findall(lt)) < 2 or len(_LETTER.findall(rt)) < 2:
        return False
    last = lt.split()[-1].lower().strip(",")
    return last in _BEFORE_NUMBER or rt[0] in ".,;:%)" or (len(lt.split()) >= 2 and len(rt.split()) >= 3)


def _other_size_label(left: OcrLine, right: OcrLine, gap: float) -> bool:
    """Bir cümlenin yanında, ondan belirgin başka boyda yazılmış ve sözcük aralığından uzakta duran kısa yazı (en
    çok iki sözcük) başka bir öğedir. Örnek: açıklama kutusunun solunda kalan "Buy" sekmesi (yazısı 1,3
    kat iri, 40 piksel ötede) "Buy Reduces Reticle Sway…" diye cümleye katılıp "Satın alın Reticle Sway…"
    çevrildi. Cümlenin içindeki kalın sayı ya da kopmuş sözcük aynı boydadır."""
    lw, rw = len((left.text or "").split()), len((right.text or "").split())
    # ("Buy" | "over 10s." da birleşmişti, "10 saniyeden fazla satın alın" diye çevrildi: öteki yanın
    # iki sözcük olması yeter. İkisi de tek sözcükse (iri sayı ile etiketi) karışılmaz.)
    if not ((lw <= 2 and rw >= 2) or (rw <= 2 and lw >= 2)):
        return False
    ca, cb = _core_height(left), _core_height(right)
    return max(ca, cb) / max(1.0, min(ca, cb)) >= 1.2 and gap > 0.75 * min(left.h, right.h)


def _same_row(a: OcrLine, b: OcrLine) -> bool:
    """İki OCR parçası aynı satırın, yan yana duran parçaları mı?"""
    if a.h <= 0 or b.h <= 0:
        return False
    lo, hi = min(a.h, b.h), max(a.h, b.h)
    overlap = min(a.y + a.h, b.y + b.h) - max(a.y, b.y)
    if overlap < 0.6 * lo:
        return False                                   # aynı hizada değil
    if hi / lo > (2.2 if overlap >= 0.85 * lo else 1.6):
        return False                                   # çok farklı yazı boyu: başka bir öğe
    gap = max(a.x, b.x) - min(a.x + a.w, b.x + b.w)   # aradaki boşluk (eksiyse üst üste biniyorlar)
    left, right = (a, b) if a.x <= b.x else (b, a)
    lt, rt = (left.text or "").strip(), (right.text or "").strip()
    if _label_then_sentence(lt, left.h, rt, gap) or _other_size_label(left, right, gap):
        return False                                   # yandaki etiket cümleye katılmaz
    if gap <= 1.2 * hi:
        return True
    # Windows OCR açıklamanın içindeki kalın sayıyı ("1", "50%") çoğu zaman okuyamıyor; satırın iki yanı arada bir
    # sözcüklük boşlukla kalıyor ("Regenerates" … "Mod Power per second. Lasts", "Reduces Stamina Consumption by" …
    # ". Lasts"). Aynı hizada, aynı boyda, solu cümle sonu olmayan iki parça bu boşlukta da birleşir.
    ca, cb = _core_height(a), _core_height(b)
    if (gap <= 2.6 * hi or gap <= 3.2 * max(ca, cb)) and overlap >= 0.85 * lo \
            and max(ca, cb) / max(1.0, min(ca, cb)) <= 1.35 and _missing_number_between(lt, rt):
        return True
    # Parlayan bir nesne (ör. kılıç ışığı) sözcüğün ortasından geçince OCR satırı ikiye böler: sağdaki parça küçük
    # harfle başlıyor ve soldaki cümle sonu değilse aynı cümlenin devamıdır, daha geniş boşlukta da birleşir. Aynı
    # cümlenin parçaları aynı boydadır: bir kayıtta açıklamanın "and" sözcüğü (yazı boyu 25) ile 95
    # piksel ötedeki, kutunun yarısını örttüğü "Sell" sekmesinin kırıntısı "ell" (boyu 33) birleşti ("…by 20% and
    # ell Grey Health Regen…").
    return gap <= 3.0 * hi and rt[:1].islower() and bool(lt) and lt[-1] not in ".!?:;" \
        and max(ca, cb) / max(1.0, min(ca, cb)) <= 1.25


def _outside_label(a: OcrLine, b: OcrLine, items: list[OcrLine]) -> bool:
    """Soldaki kısa parça, sağındaki paragrafın dışında duran bir etiket mi (satıcı ekranında açıklama kutusunun
    hemen solundaki "Buy" düğmesi)? Sağdaki parçanın başladığı yerden üstündeki/altındaki satırlar da başlıyor
    (paragrafın sol kenarı), soldakinin başladığı yerden başka hiçbir satır başlamıyorsa öyledir. Tanı kayıtları:
    "…sources ignite Buy TARRED entities, dealing…" diye okunup çevirinin ortasına "Satın Al" giriyordu."""
    left, right = (a, b) if a.x <= b.x else (b, a)
    if len((left.text or "").split()) > 2 or len((right.text or "").split()) < 3:
        return False
    gap = right.x - (left.x + left.w)
    if gap < 0.3 * max(left.h, right.h):
        return False                                   # bitişik: aynı satırın sözcüğü
    edge = near = 0
    mid = right.y + right.h / 2
    for it in items:
        if it is left or it is right:
            continue
        dy = abs((it.y + it.h / 2) - mid)
        if dy < 0.6 * right.h or dy > 3.5 * right.h:
            continue                                   # aynı satır ya da uzak
        if abs(it.x - right.x) <= 0.5 * right.h and len((it.text or "").split()) >= 2:
            edge += 1
        if abs(it.x - left.x) <= 0.5 * right.h:
            near += 1
    return edge >= 1 and near == 0


def merge_row_fragments(lines: list[OcrLine]) -> list[OcrLine]:
    """Aynı satırın parçalarını soldan sağa tek satırda birleştirir; satırları yukarıdan aşağı sıralar.

    Windows OCR bir satırı yazı tipi ya da renk değişince (ör. kalın sayılar, kırmızı "BLEEDING") birkaç
    parçaya bölebiliyor. Parçalar ayrı ayrı çevrilince anlamsız sonuç çıkıyordu (Remnant 2 eşya açıklamaları).
    Aralarında büyük boşluk olan parçalar (ayrı sütunlar, düğmeler) ayrı kalır."""
    items = []
    for ln in lines:
        text = clean_ocr_text(ln.text)
        if text.strip():
            items.append(ln if text == ln.text else OcrLine(text, ln.x, ln.y, ln.w, ln.h, ln.core, ln.dot))
    n = len(items)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    order = sorted(range(n), key=lambda i: items[i].y + items[i].h / 2)
    for pos, i in enumerate(order):
        a = items[i]
        for j in order[pos + 1:]:
            b = items[j]
            if (b.y + b.h / 2) - (a.y + a.h / 2) > max(a.h, b.h):
                break                                  # sıralı: bundan sonrakiler daha aşağıda
            if _same_row(a, b) and not _outside_label(a, b, items):
                parent[find(i)] = find(j)
    groups: dict[int, list[OcrLine]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(items[i])
    rows = []
    for group in groups.values():
        group.sort(key=lambda ln: ln.x)
        if len(group) == 1:
            rows.append(group[0])
            continue
        x0 = min(ln.x for ln in group)
        y0 = min(ln.y for ln in group)
        x1 = max(ln.x + ln.w for ln in group)
        y1 = max(ln.y + ln.h for ln in group)
        longest = max(group, key=lambda ln: len(ln.text.strip()))   # yazı boyu en uzun parçadan (kalın sayı değil)
        rows.append(OcrLine(" ".join(ln.text.strip() for ln in group), x0, y0, x1 - x0, y1 - y0, longest.core,
                            group[-1].dot))
    rows.sort(key=lambda ln: (round(ln.y + ln.h / 2), ln.x))
    return rows


_DESCENDER = set("gjpqyQ()[]{}|")
_TALL_MARKS = set("bdfhklt'\"!?/\\|()[]{}#%&@$")


def _has_tall(text: str) -> bool:
    """Yazıda büyük harf, rakam ya da yukarı uzanan harf/işaret var mı (kutusu satırın tepesine uzanır mı)?"""
    return any(ch.isupper() or ch.isdigit() or ch in _TALL_MARKS for ch in text)


def _text_core(text: str, h: float) -> float:
    """Kutusu harflere sıkı oturan yazının büyük harf yüksekliği tahmini. Büyük harf ya da yukarı uzanan harf (T, b,
    l) varsa kutu büyük harf boyundadır; aşağı uzanan harf (g, p, y) de varsa ~1,28 kat uzundur. Yalnızca küçük
    harfse kutu "x" boyundadır (~0,72 kat), aşağı uzanan harfle ("you") yine büyük harf boyuna yakındır."""
    h = float(h)
    tall = any(ch.isupper() or ch.isdigit() or ch in _TALL_MARKS for ch in text)
    low = any(ch in _DESCENDER for ch in text)
    if tall and low:
        return h / 1.28
    if not tall and not low:
        return h * 1.4
    return h


def words_core(words) -> float:
    """Satırın yazı boyu sözcüklerinden: aşağı uzanmayan, büyük harfli ya da yukarı uzanan harfli sözcüklerin
    kutu boylarının ortancası. OCR kutuları harflere sıkı otursa da satır boyunca eşit olsa da doğru çıkar."""
    tall = sorted(float(w[4]) for w in words
                  if str(w[0]) and not any(ch in _DESCENDER for ch in str(w[0]))
                  and any(ch.isupper() or ch.isdigit() or ch in _TALL_MARKS for ch in str(w[0])))
    if not tall:
        tall = sorted(_text_core(str(w[0]), w[4]) for w in words if str(w[0]))
    return tall[len(tall) // 2] if tall else 0.0


def _core_height(ln: OcrLine) -> float:
    """Satırın yazı boyu (büyük harf yüksekliği). Satır boyları bununla karşılaştırılır: altyazının "Clementine."
    gibi kısa ikinci satırının kutusu (aşağı uzanan harfi yok) üstündekinden kısa olduğu için ayrı öbek sayılıyor,
    çevrilmiyordu. Sözcük kutuları biliniyorsa onlardan (words_core), yoksa satırın yazısından tahmin edilir."""
    return ln.core if ln.core > 0 else _text_core(ln.text or "", ln.h)


def _inflated(ln: OcrLine) -> bool:
    """OCR'ın verdiği satır kutusu yazının boyundan çok uzun mu (yeri güvenilmez)? Örnek: Remnant 2'nin diyalog
    seçeneklerinde ilk okuma kutuları 2-3 kat uzun ve bir seçenek aşağı kaymış verdi; iki seçenek tek paragraf okunup
    birleşik çevirisi ikinci seçeneğin üstüne kondu ("bana başka bir hikaye anlatabilir misin? 1 Artık sorum yok").
    Yalnızca sözcük kutularından bilinen yazı boyuyla, en az üç sözcüklük satırda ("RMB Inspect" gibi küçük
    tuş simgeli kısa ipucunun yazı boyu yanlış çıkabiliyor)."""
    return ln.core >= 8 and ln.h > 1.9 * ln.core and len((ln.text or "").split()) >= 3


_DANGLING = frozenset(("by", "of", "to", "and", "or", "the", "a", "an", "for", "with", "in", "on", "at", "from", "per"))


def _aligned(last: OcrLine, ln: OcrLine, first: OcrLine, lh: float) -> bool:
    """Alt satır üsttekiyle aynı yerden mi başlıyor (sola yaslı), ortaları mı hizalı (ortalı altyazı) ya da sonları
    mı (sağa yaslı)? Paragrafın satırları böyledir; açıklamanın altındaki fiyat, düğme ipucu değildir."""
    tol = 1.5 * lh
    left = abs(ln.x - last.x) <= tol or abs(ln.x - first.x) <= tol
    center = abs((ln.x + ln.w / 2) - (last.x + last.w / 2)) <= tol
    right = abs((ln.x + ln.w) - (last.x + last.w)) <= 0.5 * lh   # sağa yaslı (satıcının sözü: kısa son satır "help.")
    # ya da üsttekinin büyük kısmının altından geçiyor (başına yandaki yazıdan kırıntı karışmış satır: "Mater!, deals …")
    # (Alttaki satır kısaysa, en çok üç sözcük ve üsttekinin yarısından dar, bu sayılmaz: bir kayıtta
    # satıcının sağa yaslı sözünün altına gelen eşya adı "…my stories or my Sanguine Vapor" diye söze katıldı. Cümlenin
    # taşan sonu paragrafla aynı kenardan başlar, aynı kenarda biter ya da ortalıdır.)
    short, long_ = min(ln.w, last.w), max(ln.w, last.w)
    shared = min(ln.x + ln.w, last.x + last.w) - max(ln.x, last.x)
    under = short >= 0.25 * long_ and shared >= 0.6 * short \
        and (len((ln.text or "").split()) >= 4 or ln.w >= 0.5 * last.w)
    # ya da üst satır yarım kalmış ("...Melee Speed by") ve alttaki biraz içeriden başlıyor: alt satırın başındaki
    # kalın sayı ("15%.") okunamamış (örnek: "Lasts 20s." ayrı şerit olup "15%." açıkta kalıyordu)
    words = (last.text or "").split()
    indent = ln.x - min(last.x, first.x)
    dangling = bool(words) and words[-1].lower() in _DANGLING and 0 < indent <= 4 * lh
    if not (left or center or right or under or dangling or _carried_over(last, ln, lh)):
        return False
    return left or dangling or len(_LETTER.findall(ln.text or "")) >= 2   # ortadaki/sağdaki fiyat katılmaz


def _carried_over(last: OcrLine, ln: OcrLine, lh: float) -> bool:
    """Üst satır cümlenin ortasında bitiyor (son sözcüğünün ardında noktalama yok), alt satır küçük
    harfle sürüyor ve üsttekinin eni içinde mi? Öyleyse alttaki, ortalı altyazının taşan ikinci satırıdır.

    Örnek (çevrim dışı): "But the crystals he sells are like nothing I've ever seen—might be just what
    you're" / "looking for." ve "…It'll keep you on your" / "feet for days." altyazılarında ikinci satırın kutusu
    yazısından 200 piksel geniş geldi (solundaki desen kutuya girmiş: iki seferde de kutu x=1557'den başlıyor).
    Satırların ortaları tutmadığı için ikinci satır ayrı öbek oldu, tek başına çevrildi ("Arıyorum.", "Günlerdir
    ayakları."); ilki 4,3 saniye öyle kaldı. Başlık / alt başlık ("Pipe Bomb" / "Grenade") büyük harfle başlar,
    biten cümlenin altındaki satır ise yeni bir cümledir: ikisi de bu kurala girmez. Alt satır ya cümleyi bitirir
    ("looking for.") ya da en az dört sözcüktür: küçük harfle okunmuş düğme ipucu ("spc Buy") cümleye katılmaz."""
    prev, cur = (last.text or "").rstrip(), (ln.text or "").strip()
    if len(prev.split()) < 4 or not prev[-1:].isalpha() or not cur[:1].islower():
        return False
    if len(_LETTER.findall(cur)) < 2 or ln.w >= last.w:
        return False
    if len(cur.split()) < 4 and cur.rstrip("\"'”’)")[-1:] not in ".!?…":
        return False
    return ln.x >= last.x - 0.5 * lh and ln.x + ln.w <= last.x + last.w + 0.5 * lh


def _same_size_sentences(last: OcrLine, ln: OcrLine, ratio: float) -> bool:
    """Yazı boyları (sözcük kutularından) farklı ölçülmüş ama KUTULARI aynı boyda, alt alta iki cümle satırı
    aynı paragrafın satırları mı? Parlak zeminde Windows'un sözcük kutuları şişiyor, yazı boyu olduğundan büyük
    çıkıyor (aynı altyazının iki satırı 33 ve 45-47). Örnek: "And while you're over there, see if
    you can figure out what's going on with that" / "old Mudtooth. He's got some crazy stories…" iki ayrı öbek oldu
    (satır başları 26 piksel ayrı: "aynı kenar" payının 0,2 piksel dışında), bir saniye boyunca iki yarım şerit
    görüldü. Başlık / alt başlık çifti ("Pipe Bomb" / "Grenade") kısa satırlardır ve kutuları da farklı boydadır."""
    if ratio > 1.5 or min(len((last.text or "").split()), len((ln.text or "").split())) < 4:
        return False
    if max(last.h, ln.h) > 1.15 * max(1.0, min(last.h, ln.h)):
        return False
    shared = min(last.x + last.w, ln.x + ln.w) - max(last.x, ln.x)
    return shared >= 0.8 * min(last.w, ln.w)


def _runs_on(last: OcrLine, ln: OcrLine, ratio: float) -> bool:
    """Üstteki satır cümleyi bitirmeden kesiliyor, alttaki küçük harfle sürdürüyor ve ikisi aynı eksende
    ortalı mı: kutularından biri şişkin okunmuş (boyları farklı) olsa da aynı altyazının iki satırı mı?

    Örnek (2560x1440): "Truth is nobody knows—maybe not even Ford
    himself. Personally, I think ford's just" (kutu 1179x40) / "tough as dirt and refuses to die." (450x30). Boy oranı
    1,33 olduğu için iki ayrı öbek oldu; ekranda 2,3 saniye iki yarım şerit durdu ("…Kişisel olarak, Ford sadece" /
    "Toprak gibi sert ve ölmeyi reddediyor."), sonra birleşti. Başlık ile altındaki açıklama böyle değildir: başlık
    kısadır, sözcükleri büyük harfle başlar ("Ring of the Forest Spirit") ya da açıklama büyük harfle başlar; yan yana
    sütunlar da ortalı değildir."""
    if ratio > RUNS_ON_RATIO:
        return False
    prev = (last.text or "").rstrip().rstrip("\"'”’)")
    nxt = (ln.text or "").lstrip().lstrip("\"'“‘(")
    words = prev.split()
    if len(words) < RUNS_ON_WORDS or len(nxt.split()) < 2:
        return False
    if prev[-1:] in ".!?…:;" or not nxt[:1].islower():
        return False
    if all(w[:1].isupper() or w.lower() in _TITLE_SMALL or not w[:1].isalpha() for w in words):
        return False                                   # başlık biçimi: her sözcüğü büyük harfle başlıyor
    return abs((ln.x + ln.w / 2) - (last.x + last.w / 2)) <= 0.75 * max(last.h, ln.h, 1.0)


RUNS_ON_RATIO = 1.5     # ... boyları en çok bu kadar farklıysa (daha büyüğü başka yazıdır)
RUNS_ON_WORDS = 6       # ... üst satır en az bu kadar sözcükse (dolduğu için bölünmüş satır; başlık kısadır)
_TITLE_SMALL = frozenset(("of", "the", "and", "to", "in", "a", "an", "for", "on", "at", "or"))


def _title_after_sentence(last: OcrLine, ln: OcrLine) -> bool:
    """Üstteki satır cümleyi kapatıyor (nokta, soru/ünlem imi; ardında kapanan tırnak olabilir), alttaki ise
    kısa bir başlık mı (en çok dört sözcük, her biri büyük harfle başlıyor, sonunda noktalama yok)?

    Örnek: satıcının sözünün ("…You owe me enough already.") hemen altında açılan eşya kutusunun
    başlığı ("Decayed Margin", yazı boyu 1,2 kat) aynı paragrafa katıldı; söz "… zaten yeterince borçlusun". Bozulmuş
    Marjin" diye çevrildi. Yazı boyu farkı ayırma eşiğinin (1,2) tam üstündeydi."""
    prev = (last.text or "").rstrip().rstrip("\"'”’")
    words = (ln.text or "").split()
    if prev[-1:] not in ".!?" or not 1 <= len(words) <= 4:
        return False
    if words[-1][-1:] in ".!?,;:…" or not any(len(_LETTER.findall(w)) >= 3 for w in words):
        return False
    return all(w[:1].isupper() or w.lower() in _TITLE_SMALL for w in words) and words[0][:1].isupper()


def _wrapped_tail(last: OcrLine, ln: OcrLine) -> bool:
    """Uzun bir satırın altındaki kısa satır, cümlenin taşan sonu mu ("...large enough to crush" / "you.")? Tek
    sözcüklük satırın boyu güvenilir ölçülemiyor; başlığın altındaki alt başlık ("Pipe Bomb" / "Grenade") ise kısa
    bir satırın altında durur."""
    prev = (last.text or "").split()
    return (len(prev) >= 5 and len((ln.text or "").split()) <= 3 and last.w >= 2.5 * ln.w
            and prev[-1][-1:] not in ".!?:")


TITLE_RATIO = 1.1       # biten cümlenin altındaki başlık en az bu kadar başka boydaysa ayrı öbektir


def _paragraph_groups(lines: list[OcrLine]) -> list[list[OcrLine]]:
    """OCR satırlarını öbeklere ayırır: alt alta, aralıksız, aynı boydaki yazının satırları bir öbek (paragraf).
    Başlık ile altındaki küçük alt başlık (ör. "Pipe Bomb" / "Grenade", yazı boyu ~1,3 kat farklı) ayrı öbek olur."""
    paras: list[list[OcrLine]] = []
    for ln in merge_row_fragments(lines):
        if meter_line(ln.text or ""):
            # Ölçüm satırı hiçbir paragrafa katılmaz. Örnek:
            # sayaç satırı, hemen altındaki oyun etiketiyle ("Ward 13") tek öbek okundu; birleşik yazıda başka sözcük
            # de olduğu için "ölçüm satırı" sayılmadı, çevrildi ve sayacın üstünde 22 saniye eski sayılarla durdu.
            continue
        best, best_gap = None, None
        for para in paras:
            last = para[-1]
            lh = max(last.h, ln.h, 1.0)
            gap = ln.y - (last.y + last.h)
            if not _has_tall(ln.text or ""):
                # Büyük harfi, rakamı, yukarı uzanan harfi olmayan satırın ("over", "sources once") kutusu satırın
                # tepesinden değil küçük harflerin tepesinden başlar: aradaki boşluk olduğundan büyük görünür.
                # Örnek: açıklamanın son satırı "over 10s." paragrafa katılmadı, İngilizce kaldı.
                gap -= 0.3 * _core_height(ln)
            if not -lh * 0.6 <= gap <= lh * 0.9:
                continue
            if (_inflated(last) or _inflated(ln)) and \
                    (ln.y + ln.h / 2) - (last.y + last.h / 2) > 2.2 * max(_core_height(last), _core_height(ln)):
                continue   # kutusu şişkin satırlar birbirine değiyor ama yazıları bir paragrafın satırları kadar yakın değil
            if len(para) >= 2:   # paragrafın satır aralığından belirgin büyük boşluk: alttaki ayrı bir öğe
                prev_gap = last.y - (para[-2].y + para[-2].h)
                if gap > max(prev_gap, 0.0) + lh * 0.35:
                    continue
            overlap = ln.x < last.x + last.w and ln.x + ln.w > last.x
            if not (overlap or abs(ln.x - para[0].x) < lh * 4):
                continue
            if not _aligned(last, ln, para[0], lh):
                continue   # satırın ortasının altındaki fiyat ya da düğme ("150 @", "SPC Buy") paragrafa katılmaz
            if len(para) == 1 and len(_LETTER.findall(last.text or "")) < 2 and len(_LETTER.findall(ln.text or "")) >= 2:
                continue   # üstteki tek başına fiyat/sayı ("250@") altındaki başlığın ("Pipe Bomb") ilk satırı değil
            ca, cb = _core_height(last), _core_height(ln)
            ratio = max(ca, cb) / max(1.0, min(ca, cb))
            same_left = abs(ln.x - last.x) <= 0.6 * lh
            if ratio > (1.8 if same_left else 1.2) and not (ratio <= 2.0 and _wrapped_tail(last, ln)) \
                    and not _same_size_sentences(last, ln, ratio) and not _runs_on(last, ln, ratio):
                continue                               # farklı yazı boyu: başlık / alt başlık
            if ratio > TITLE_RATIO and _title_after_sentence(last, ln):
                continue                               # biten cümlenin altında başka boyda başlık
            if best_gap is None or gap < best_gap:
                best, best_gap = para, gap
        if best is not None:
            best.append(ln)
        else:
            paras.append([ln])
    return _attach_row_fragments(paras)


_NUMBER_TOKEN = re.compile(r"^[(+\-]?\d+(?:[.,]\d+)*(?:%|[a-zA-Z]{1,2})?[.,;:)]?$")


def _attach_row_fragments(paras: list[list[OcrLine]]) -> list[list[OcrLine]]:
    """Paragrafın bir satırıyla aynı hizada, paragrafın içinde (sol ve sağ kenarları arasında) kalan tek satırlık
    parça o satıra katılır. Kalın sayı ("10%") okunamayınca satırın gerisi ("additional") geniş boşlukla ayrı kalıyor,
    tek başına çevrilip ("ek olarak") paragrafın şeridini yerinden ediyordu (şerit gidip gelip duruyordu)."""
    multi = [p for p in paras if len(p) >= 2]
    if not multi:
        return paras
    out: list[list[OcrLine]] = []
    for p in paras:
        if len(p) != 1:
            out.append(p)
            continue
        f = p[0]
        ftext = (f.text or "").strip()
        if len(_LETTER.findall(ftext)) < 2 and not all(_NUMBER_TOKEN.match(t) for t in ftext.split()):
            out.append(p)                              # fiyat, simge kırıntısı ("250@"): katılmaz
            continue
        target = None
        for q in multi:
            left = min(ln.x for ln in q)
            right = max(ln.x + ln.w for ln in q)
            lh = sum(ln.h for ln in q) / len(q)
            if f.x < left - 0.5 * lh or f.x + f.w > right + 1.0 * lh:
                continue                               # paragrafın dışında: yan sütun, düğme
            for idx, ln in enumerate(q):
                lo = min(ln.h, f.h)
                if min(ln.y + ln.h, f.y + f.h) - max(ln.y, f.y) < 0.85 * lo:
                    continue
                ca, cb = _core_height(ln), _core_height(f)
                if max(ca, cb) / max(1.0, min(ca, cb)) > 1.35:
                    continue
                gap = max(ln.x, f.x) - min(ln.x + ln.w, f.x + f.w)
                if -0.3 * lh <= gap <= 6.0 * lh:
                    target = (q, idx)
                    break
            if target:
                break
        if target is None:
            out.append(p)
            continue
        q, idx = target
        ln = q[idx]
        a, b = (ln, f) if ln.x <= f.x else (f, ln)
        x0, y0 = min(ln.x, f.x), min(ln.y, f.y)
        x1, y1 = max(ln.x + ln.w, f.x + f.w), max(ln.y + ln.h, f.y + f.h)
        q[idx] = OcrLine(a.text.strip() + " " + b.text.strip(), x0, y0, x1 - x0, y1 - y0, ln.core, b.dot)
    return out


@dataclass
class Block:
    """Ekranda yeri belli bir yazı öbeği (yerinde çeviri şeridi için)."""
    text: str
    x: float
    y: float
    w: float
    h: float
    line_h: float
    shaky: bool = False   # satırlarından birinin OCR kutusu yazıdan çok uzun: yeri güvenilmez (bkz. _inflated)


def group_blocks(lines: list[OcrLine]) -> list[Block]:
    blocks = []
    for group in _paragraph_groups(lines):
        text = clean_ocr_text(join_lines(group))
        if not text:
            continue
        x0 = min(ln.x for ln in group)
        y0 = min(ln.y for ln in group)
        x1 = max(ln.x + ln.w for ln in group)
        y1 = max(ln.y + ln.h for ln in group)
        line_h = sum(ln.h for ln in group) / len(group)
        blocks.append(Block(text, x0, y0, x1 - x0, y1 - y0, line_h, any(_inflated(ln) for ln in group)))
    return blocks


_WORD3 = re.compile(r"[^\W\d_]{3,}", re.UNICODE)
_VOWEL = re.compile(r"[aeıioöuüyâîû]", re.IGNORECASE)


# Fiyat: sayı (ya da sayının yanlış okunuşu) ve para simgesinin okunuşu. "500 @" fiyatı "GOO @" okunuyor ("YAPIŞKAN
# MADDE @"); simge "ø" da okunuyor ("ooø"; bunda baş yalnızca rakam ya da rakama benzeyen harf olabilir: "Snø",
# "sjø" sözcüktür). Örnek: yan yana iki fiyat tek yazı okundu ("Soo@ Zeoo@") ve çevrildi; fiyat eşya
# adının satırına da yapıştı ("ooø Strong Drink", "RMB Inspect 500@").
# ("1,000 [simge]" → "lioooø", "i,oooø", "1,08öØ" de okunuyor; "lioooø spc Buy" çevrilip
# şerit oldu. "ø"den önceki rakama benzeyen harfler genişletildi.)
# ("1,000 [simge]" → "T;ooo @": binlik ayraç ";" de okunuyor; şerit 3 sn durdu.)
_PRICE_1 = r"(?:[\w,.;:']{1,6}\s*[@©®]|[oO0-9,.sSgGAIlLiJjöÖzZbBqQ]{1,6}\s*[øØ])"
_PRICE = re.compile(rf"^(?:\W*{_PRICE_1}\W*){{1,4}}$")
# Yazının başına/sonuna yapışmış fiyat (içinde rakam ya da "oo" olmalı: "me @ noon" fiyat değildir)
_PRICE_LEAD = re.compile(rf"^\W*(?=[\w,.']*(?:\d|[oO]{{2}})){_PRICE_1}\s+(?=\S)")
_PRICE_TAIL = re.compile(rf"(?<=\S)\s+(?=[\w,.']*(?:\d|[oO]{{2}})){_PRICE_1}\W*$")
# Para simgesi okunmayınca aynı fiyat "soo 0", "SOO", "soo o," diye geliyor (çevrim dışı model bunu
# "- Evet." diye çevirdi, şerit fiyatın üstünde kaldı). Baş harfi 5/9'a benzeyen, gerisi sıfır olan kısa yazı.
# Başka okunuşlar: "1,500 [simge]" → "Asoo é" ("Sorun değil" diye çevrildi), "500 [simge]" → "SOO CD" ("SO CD").
# Yani: en çok üç harf/rakamlık baş (5→s, 1→A/I/l, 6→G), ardından iki-üç sıfır (o/O/0), istenirse boşluk ve simgenin
# okunuşu olan bir-iki işaret. "Good", "Soon", "Too", "Solo", "Zoo" bunlara uymaz.
# (Aynı fiyat kutusundan art arda "son CD," → "Oğlum CD," ve "SOO 'Dj" → "- Evet ."
# okunup çevrildi. Simgenin okunuşu üç işaret de olabiliyor (içinde harf olmayan bir işaret varsa); "500"ün son
# sıfırı "n" okunabiliyor: o zaman ardındaki parça küçük harfle başlamıyorsa ("son of" gerçek yazıdır).)
_FAKE_NUMBER = re.compile(r"^\W*[sSgGAIl1-9,.]{0,3}[oO0]{2,3}"
                          r"(?:\s+\S{1,2}|\s+(?=\S*[^\w\s])\S{3}|\s*[^\w\s]{1,2})?\W*$")
_FAKE_NUMBER_N = re.compile(r"^\W*[sS5][oO0][nN]\s+(?![a-z])\S{1,3}\W*$")
# Binlik ayraçlı fiyatın harf gibi okunuşu: "250,000 [simge]" → "2So,ooo o" (iki oturumda
# satıcı ekranındaki fiyatın üstünde 10 sn'ye varan sürelerle "2Yani, ah ah" / "2 Öyleyse..." şeridi durdu), "1,000"
# → "l,ooc". Bütün harfleri rakama benzeyen, ayraçtan sonra üçer haneli parça; ardında simgenin kısa okunuşu olabilir.
_FAKE_DIGITS = "oO0-9lIsSgGAcCqQzZbBD"
_FAKE_THOUSANDS = re.compile(rf"^\W*[{_FAKE_DIGITS}]{{1,3}}(?:[,.][{_FAKE_DIGITS}]{{3}})+(?:\s+\S{{1,2}}){{0,2}}\W*$")


# Yazı cümle sonuyla mı bitiyor (ardından kapanan tırnak/ayraç olabilir)? bkz. ScreenWorker._grown_from
_SENTENCE_DONE = re.compile(r"[.!?…][\"'”’)\]]*\s*$")
# Açılışı olmayan kapanış ayracıyla biten kısa kırıntı: "Oit)" ("(Büyük)" diye 0,8 sn çevrildi), "Ill]"
# ("Hasta]", 0,4 sn). Bir etiketin ya da "[chuckle]" gibi bir notun sonu okunmuştur.
_BRACKET_TAIL = re.compile(r"^[^\[\](){}]{1,6}[\])}][\s.,!?;:]*$")


# Ölçüm satırı: ekran kartı yazılımının ya da oyunun köşeye yazdığı sayaçlar. Örnek:
# "FPS 78 | GPU 58 % | CPU 48 % | LAT 44.2 ms" satırının tamamı zaten eleniyordu (çoğu rakam)
# ama parçası "GPU 58" okunup çevrildi; sayı her an değiştiği için de sürekli yeni çeviri isteği demekti.
# İçinde rakam olan, bütün sözcükleri ölçüm adı/birimi olan (tek harfler ayraç sayılır: "|" → "I", "l") yazı.
_METER_WORDS = frozenset((
    "FPS", "GPU", "CPU", "RAM", "VRAM", "MEM", "LAT", "PCL", "PING", "MS", "GB", "MB", "HZ", "MHZ", "GHZ", "RPM",
    "FAN", "TEMP", "AVG", "MIN", "MAX", "LOW"))
_METER_LABELS = frozenset(("FPS", "GPU", "CPU", "RAM", "VRAM", "LAT", "PCL", "PING"))
_LETTER_RUN = re.compile(r"[^\W\d_]+", re.UNICODE)


_METER_DIGITS = re.compile(r"[IlO]+")       # rakam yerine okunan harfler: "111" → "Ill", "10" → "IO"


def meter_line(text: str) -> bool:
    """Ölçüm satırı (ya da parçası) mı: "GPU 58", "FPS 78 | GPU 58 %", "LAT 44.2 ms", "CPU 48 % I GPU 61"?

    Rakamı harf okunmuş ("FPS Ill": 111) ya da yanında yalnızca ayraç kalmış ("| CPU") parça da öyledir.
    Örnek: "FPS Ill" → "FPS III", "| CPU" → "| İşlemci" diye
    çevrildi; sayacın üstünde 20 saniye şerit durdu. Tek başına ölçüm adı ("CPU": ayar menüsündeki etiket) değildir."""
    t = text or ""
    runs = _LETTER_RUN.findall(t)
    words = [r.upper() for r in runs if len(r) > 1 and not _METER_DIGITS.fullmatch(r)]
    if not words or not all(w in _METER_WORDS for w in words) or not any(w in _METER_LABELS for w in words):
        return False
    return any(ch.isdigit() for ch in t) or "|" in t or any(len(r) > 1 and _METER_DIGITS.fullmatch(r) for r in runs)


def plausible_text(text: str) -> bool:
    """Gerçek yazı mı? OCR'ın oyun görüntüsündeki desenlerden uydurduğu harf yığınlarını eler."""
    t = (text or "").strip()
    if _PRICE.match(t) or _FAKE_NUMBER.match(t) or _FAKE_THOUSANDS.match(t) or _FAKE_NUMBER_N.match(t):
        return False
    if meter_line(t):
        return False
    if _BRACKET_TAIL.match(t):
        return False
    words = t.split()
    if words and all((w.isalpha() and w.islower() and len(w) <= 4) or w.isdigit() for w in words):
        # kutunun örttüğü etiketin kırıntısı ("ance", "e rves", "eves"): "köken", "Havvalar"; yanında sayıyla da
        # ("wag 13" çevrilmişti). Gerçek etiket büyük harfle başlar ("Wave 13").
        return False
    letters = len(_LETTER.findall(t))
    words = _WORD3.findall(t)
    if letters < 3 or not words:
        return False
    compact = re.sub(r"\s", "", t)
    if letters / max(1, len(compact)) < 0.6:          # çoğu rakam ve işaret: sayaç, HUD
        return False
    voiced = sum(1 for w in words if not w.isascii() or _VOWEL.search(w))
    return voiced >= max(1, (len(words) + 1) // 2)


CORNER_LETTERS = 3      # köşede duran, bu kadar ya da daha az harfli ...
CORNER_SIZE = 0.016     # ... satırı ekran yüksekliğinin bu kadarından alçak (1080 pikselde 17) tek sözcük göstergedir
CORNER_X, CORNER_Y = 0.15, 0.12     # köşe: ekranın yanlardan ve üstten / alttan bu kadarı


def corner_scrap(text: str, rect, line_h: float, screen) -> bool:
    """Ekranın köşesindeki çok küçük gösterge yazısının kırıntısı mı ("Pro": "Profesyonel" diye çevriliyordu)? Tek, kısa
    sözcük; satırı çok alçak; tamamı köşede. Olağan boydaki kısa düğme yazısı ("Map", "Buy") böyle değildir.
    rect: yazının, screen: ekranın yeri (x, y, genişlik, yükseklik)."""
    parts = (text or "").split()
    if len(parts) != 1 or not screen or screen[2] <= 0 or screen[3] <= 0:
        return False
    if len(_LETTER.findall(parts[0])) > CORNER_LETTERS or line_h > CORNER_SIZE * screen[3]:
        return False
    x, y, w, h = rect
    sx, sy, sw, sh = screen
    side = x + w <= sx + CORNER_X * sw or x >= sx + (1.0 - CORNER_X) * sw
    edge = y + h <= sy + CORNER_Y * sh or y >= sy + (1.0 - CORNER_Y) * sh
    return side and edge


_GOOD_TOKEN = re.compile(r"^[\"'“‘(\[]*[^\W\d_]+(?:['’-][^\W\d_]+)*[\"'”’)\].,!?;:…]*$", re.UNICODE)


_EN_FUNCTION = frozenset((
    "the", "a", "an", "and", "to", "of", "in", "is", "it", "you", "i", "my", "your", "that", "this", "for", "on",
    "with", "be", "have", "had", "as", "at", "are", "was", "but", "not", "what", "me", "we", "can", "do"))
# Gündelik İngilizce iki harfli sözcükler (OCR kırıntısı "re", "te", "ll", "ve" bunlardan değil)
_EN_SHORT = frozenset((
    "am", "an", "as", "at", "be", "by", "do", "eh", "er", "go", "ha", "he", "hi", "hm", "if", "in", "is", "it",
    "me", "mm", "my", "no", "of", "oh", "ok", "on", "or", "ow", "ox", "so", "to", "uh", "um", "up", "us", "we",
    "ya", "ye", "yo", "ah", "aw", "ma", "pa", "id", "ad", "ax", "ex", "lo", "em", "ol"))


# Çift kısa tire ("--") de uzun tiredir: Windows aynı tireyi "--", satır okuyucu model "—" okuyor.
# Örnek: "…I've ever seen--might be just what you're looking for." okunuşu "seen--might" yüzünden
# bozuk sayıldı (puanı 3,5 düşük); ikiye bölünmüş ilk okunuşun yerine bu birleşik okunuş geçemedi (bkz. _grown),
# iki yarım şerit 4 saniye ekranda kaldı.
_DASH_SPLIT = re.compile(r"(?:[\s\u2014\u2013]|-{2,})+")
_DOUBLE_HYPHEN = re.compile(r"(?<=[^\W\d_])\s?-{2}\s?(?=[^\W\d_])")
_INVISIBLE = re.compile("[\u200b-\u200d\u2060\ufeff]")      # genişliği sıfır olan boşluklar ve birleştiriciler
# Kesmeyle başlayan kısa sözcük: konuşma dilindeki kısaltmalar ("good 'un", "young 'uns", "tell 'im",
# "nice 'n' easy"). Sözcük kırıntısı sayılmaz (bkz. _token_counts). YALNIZCA bu sözcükler: kesmeden sonra gelen her
# kısa parça geçerli sayılırsa kenarından kesilmiş yazının kırıntısı da ("'ou mean the guy with the": baştaki Y
# alanın dışında) düzgün görünür; o satırın yerine geçecek temiz okunuş aranmaz (kayıtları yeniden
# okutmada görüldü). ('em, 'er zaten _EN_SHORT'ta; 'til, 'bout, 'cause gibi uzunlar kırıntı kuralına girmez.)
_APOS_SHORT = re.compile(r"^[\"“(\[]*['’‘](?:un|uns|im|n)[\"”)\].,!?;:…'’]*$")


def _token_counts(text: str) -> tuple[int, int]:
    # Uzun tire sözcük ayırır: "seen—might", "though—more" iki düzgün sözcüktür. Önceden tek parça sayılıp
    # "bozuk" çıkıyordu; içinde uzun tire geçen her altyazı bozuk okunmuş sayılıyor, her okumada boşuna ikinci (beyaz
    # yazı) okuma yapılıyor (ikinci okumalar 0,3-1,0 sn sürebilir),
    # doğru okunuş da yanlış ilk okunuşun yerine geçemiyordu (_later_reading_wins bozuk okunuşu geçirmez).
    tokens = [t for t in _DASH_SPLIT.split(text or "") if t]
    words = {t.strip(".,!?;:'\"“”‘’()[]…-").lower() for t in tokens}
    english = len(words & _EN_FUNCTION) >= 2
    good = bad = 0
    for tok in tokens:
        letters = _LETTER.findall(tok)
        if not letters or any(ch.isdigit() for ch in tok):
            continue                                   # sayı ("4m", "30s", "x44"): ne iyi ne kötü
        core = tok.strip(".,!?;:'\"“”‘’()[]…")
        if "å" in tok or "Å" in tok or (len(core) >= 4 and core[0].islower() and not core.islower()
                                         and any(ch.isupper() for ch in core[1:])):
            bad += 1   # "Back Ågain", küçük harfle başlayıp içinde büyük harf olan "tHat": bozuk ("QuickSlot" değil)
            continue
        if english and _APOS_SHORT.match(tok):
            # "good 'un", "young 'un", "get 'em": kesmeyle başlayan kısaltma, kırıntı değil. Örnek:
            # "…can't think of another good 'un. …" altyazısının DOĞRU okunuşu bozuk sayılıyordu: her
            # okumada boşuna ikinci geçiş yapıldı (okuma 0,77 sn, şerit 2,1 sn geç) ve 1,3 sn sonra gelen düzgün
            # okunuş, bozuk ilk okunuşun ("…good un. … come erne.") yerine geçemedi (_later_reading_wins bozuk
            # görünen okunuşu geçirmez); yanlış okunuşun çevirisi 8,9 sn ekranda kaldı.
            good += 1
            continue
        if english and core.isalpha() and core.islower() and (
                (len(core) == 1 and core != "a") or (len(core) == 2 and core not in _EN_SHORT)):
            bad += 1                                   # İngilizce cümlede "re the", "u re", "t ling": sözcük kırıntısı
            continue
        if len(letters) == 1 and tok.strip(".,!?;:'\"") not in ("I", "a", "A"):
            continue                                   # tek harf: bölünmüş sözcük parçası olabilir
        if _GOOD_TOKEN.match(tok):
            good += 1
        else:
            bad += 1
    return good, bad


_SCRAP_EDGE = ".,!?;:'\"“”‘’()[]…"
_SCRAP_NUMBER = re.compile(r"^[(+\-x×]?[A-Za-z]{0,2}\d+(?:[.,:/]\d+)*(?:%|[a-zA-Z]{1,3})?[.,;:)!?]*$")
_SCRAP_JOINERS = frozenset(("-", "–", "—", "+", "&", "/", "|", ":", "x", "×", ">", "<", "→", "@", "•", "·"))
_SCRAP_NAME = re.compile(r"^(?:[A-Z][a-z]*(?:['’\-][A-Za-z][a-z]*)+|(?:[A-Z][a-z]+){2,})$")
SCRAP_MAX_WORDS = 4     # en çok bu kadar parçalı yazı "kısa"dır (kırıntı olup olmadığına bakılır)


def _scrap_counts(text: str, known) -> tuple[int, int]:
    """Yazının (kırıntı, sağlam) parça sayıları; known: sozcukler.known.

    Kırıntı: tek başına duran noktalama (","), içinde işaret ya da İngilizcede olmayan harf geçen parça
    ("•sq.,J99king€", "QäÅiS"), bilinmeyen küçük harfli sözcük ("foystlre", "koo"), harf boyu düzensiz sözcük
    ("RECIa"), "a" dışında tek küçük harf. Sağlam: bilinen sözcük, tuş adı ("SPC"), büyük harfle başlayan düzgün
    sözcük (ad, başlık: "Mudtooth's", "N'Erud", "QuickSlot"). Sayılar ("x44", "30s", "F3"), tek büyük harfler (tuş)
    ve iki harfli bilinmeyenler sayılmaz."""
    junk = solid = 0
    for tok in (text or "").split():
        if not any(ch.isalpha() for ch in tok):
            if not (any(ch.isdigit() for ch in tok) or tok in _SCRAP_JOINERS):
                junk += 1
            continue
        if any(ch.isdigit() for ch in tok):
            junk += not _SCRAP_NUMBER.match(tok)
            continue
        core = tok.strip(_SCRAP_EDGE)
        if not _GOOD_TOKEN.match(tok) or not core.isascii():
            junk += 1
            continue
        if len(core) == 1:
            junk += core.islower() and core != "a"
            continue
        low = core.lower().replace("’", "'")
        if low in sozluk._KEYS or known(low):
            solid += 1
        elif core[0].isupper() and (core.isupper() or core[1:].islower() or _SCRAP_NAME.match(core)):
            solid += 1
        elif len(core) > 2:
            junk += 1
    return junk, solid


_WORD_DASH = re.compile(r"(?<=[^\W\d_])[-\u2013\u2014](?=[^\W\d_])")


def junk_words(text: str, known) -> int:
    """Yazıdaki kırıntı parçaların sayısı (bkz. _scrap_counts); iki sözcüğün arasındaki tire boşluk sayılır:
    uzun tire kısa okununca "seen-might", "though-more" tek parça olur, ikisi de bilinen sözcük olduğu hâlde
    kırıntı çıkardı. Uzun yazının bozuk okunup okunmadığına bununla bakılır (kısa yazıda ölçü scrap_text'tir)."""
    return _scrap_counts(_WORD_DASH.sub(" ", text or ""), known)[0]


def scrap_text(text: str, known) -> bool:
    """Kısa (en çok dört parçalı) bu yazı sahnedeki desenden okunmuş bir kırıntı mı: kırıntı parçası var ve
    sağlam parçalarından az değil? ('"Loll ,', "Ale 'soverth", "koo O", "MATCHMAKING RECIa".) Küçük harfle okunmuş
    tuş adı kırıntı değildir ("spc Skip")."""
    parts = (text or "").split()
    if known is None or not parts or len(parts) > SCRAP_MAX_WORDS:
        return False
    junk, solid = _scrap_counts(text, known)
    return junk > 0 and junk >= solid


def _hard_junk(tok: str) -> bool:
    """Parça, hiçbir yazıda olmayacak biçimde mi bozuk: tek başına noktalama, içinde işaret ya da İngilizcede olmayan
    harf ("T;ooo", "Reginal(", "okå9?", "••q"), harfin arasına rakam girmiş ("vrat0i", "Ward*i3")? Yalnızca
    bilinmeyen ya da harf boyu düzensiz sözcük ("foystlre", "[chuckleJ") böyle değildir: bir harfi yanlış okunmuş
    gerçek bir sözcük olabilir."""
    if not any(ch.isalpha() for ch in tok):
        return not (any(ch.isdigit() for ch in tok) or tok in _SCRAP_JOINERS)
    if any(ch.isdigit() for ch in tok):
        return not _SCRAP_NUMBER.match(tok)
    return not _GOOD_TOKEN.match(tok) or not tok.strip(_SCRAP_EDGE).isascii()


def scrap_only(text: str, known) -> bool:
    """Kısa (en çok dört parçalı) bu yazının hiçbir yazıda olmayacak biçimde bozuk bir parçası (bkz.
    _hard_junk) var, sağlam parçası HİÇ yok mu ("vrat0i", "T;ooo @", "Ward*i3", "okå9?")? Böylesi, yazı belirirken
    yapılan okumada da çevrilmez: sahneden okunan "vrat0i" Google'a gitti (1,8 sn),
    fiyatın üstünde 3 saniye "T;oooo @" şeridi durdu, "okå9?" 1 saniye şerit oldu. Bir parçası
    sağlam olan kısa yazı ("Well, ålright.") ve yalnızca bir harfi yanlış okunmuş tek sözcük ("[chuckleJ") olduğu
    gibi çevrilir: bozuk okunmuş gerçek bir altyazı olabilir."""
    parts = (text or "").split()
    if known is None or not parts or len(parts) > SCRAP_MAX_WORDS:
        return False
    return any(_hard_junk(tok) for tok in parts) and _scrap_counts(text, known)[1] == 0


def _partial_ratio(piece: str, whole: str) -> float:
    """piece, whole'un aynı uzunluktaki en benzer parçasına ne kadar benziyor (0-1)?"""
    n = len(piece)
    if n == 0 or len(whole) < n:
        return difflib.SequenceMatcher(None, piece, whole, autojunk=False).ratio() if piece and whole else 0.0
    best = 0.0
    for i in range(len(whole) - n + 1):
        best = max(best, difflib.SequenceMatcher(None, piece, whole[i:i + n], autojunk=False).ratio())
        if best >= 0.999:
            break
    return best


def _clean_words(text: str) -> set[str]:
    """Yazının düzgün (harf, kesme işareti) en az üç harfli sözcükleri, küçük harfle ve noktalamasız."""
    out = set()
    for tok in (text or "").split():
        if _GOOD_TOKEN.match(tok):
            core = tok.strip(".,!?;:'\"“”‘’()[]…").lower()
            if len(_LETTER.findall(core)) >= 3:
                out.add(core)
    return out


def _new_words(new: str, olds: list[str]) -> bool:
    """Yeni okunuşta eskilerde olmayan, onlardaki bir sözcüğün bozuk okunuşu da sayılamayan sözcük var mı? Renkli
    anahtar sözcük değişince ("Increases FIRE damage" / "Increases SHOCK damage") yazının izi neredeyse aynı kalır;
    "long" yerine "ling", "young" yerine "youpg" okuması ise yeni yazı değildir. Sözcüğün ilk harfi düşmüş okunuşu
    ("Reggie's" yerine "Eggie's") da değildir (örnek: "ol' Reggie's" doğru okunuşunun şeridi "01' Eggie's"
    okunuşuyla değişti)."""
    return _count_new_words(new, olds, limit=1) > 0


def _count_new_words(new: str, olds: list[str], limit: int = 2) -> int:
    """_new_words'ün saydığı sözcüklerin sayısı (limit'e varınca durur)."""
    old = set()
    for t in olds:
        old |= _clean_words(t)
    count = 0
    for w in sorted(_clean_words(new) - old):
        if any(len(o) > len(w) and o.endswith(w) and len(o) - len(w) <= 2 for o in old):
            continue
        if not any(difflib.SequenceMatcher(None, w, o, autojunk=False).ratio() >= 0.6 for o in old):
            count += 1
            if count >= limit:
                break
    return count


def _different_text(new: str, olds: list[str]) -> bool:
    """Aynı yerdeki yeni okunuş, eskisinin başka (eksik, bozuk, uzamış) bir okunuşu değil de BAŞKA bir yazı mı?
    İki yazının da ötekinde olmayan sözcüğü varsa ve ya sayıları değişmişse ya da ikişer sözcükleri farklıysa.
    Aynı yerde art arda açılan eşya kutularının açıklamaları birbirine çok benzer ("Increases Movement Speed by
    10%. Lasts 60m…" / "Increases Armor by 30. Lasts 60m…"): sözcüklerinin çoğu ortak diye yenisi eskisinin
    okunuşu sanılıp eski çeviri ekranda kalıyordu."""
    joined = " ".join(olds)
    fresh, lost = _count_new_words(new, olds), _count_new_words(joined, [new])
    if not fresh or not lost:
        return False
    n, o = _numbers(new), _numbers(joined)
    return (bool(n - o) and bool(o - n)) or (fresh >= 2 and lost >= 2)


def text_score(text: str) -> float:
    """Okumanın ne kadar düzgün olduğu: düzgün sözcük sayısı, harf-işaret karışığı parçalar eksi puan."""
    good, bad = _token_counts(text)
    return good - 1.5 * bad


def looks_garbled(text: str) -> bool:
    """Okumada harf-işaret karışığı bozuk bir parça var mı (ör. "got'.gpswe")?"""
    return _token_counts(text)[1] > 0


_CLITIC_START = re.compile(r"^['\u2019](?:t|s|m|d|re|ll|ve)\b", re.IGNORECASE)


def _clipped_clitic(text: str) -> bool:
    """Satır, başı düşmüş bir kısaltmanın sonuyla mı başlıyor ("'t know. Why?")?

    Örnek: "I don't know. Why? You ready to move on or something?" altyazısının başı parlayan bıçağın
    üstündeydi; Windows OCR "'t know. Wh…" okudu. Kesme imi olağan bir satır başı sayıldığı için ("'em", tırnak)
    satır okuyucu modele verilen kırpıntı sola doğru aranmadı: model "n"nin son çizgisini "I" sanıp "I't know…"
    okudu. Aynı kareyi satırın başından alınca model doğru okuyor. "'t", "'s", "'m", "'d", "'re", "'ll", "'ve" ile
    başlayan satır, başı okunamamış satırdır ("'em", "'cause", "'til" değil)."""
    return bool(_CLITIC_START.match((text or "").lstrip()))


def garbled_sentence(text: str) -> bool:
    """Düzgün okunmuş bir cümlenin içinde bozuk parça mı var? (İkinci okuma buna değer; nitelik noktalarından ya da
    simgelerden çıkan "\\O©OOOE", "RMB |nspect" gibi kısa kırıntılar için ikinci kez okunmaz: işlemci boşa yorulmasın.)"""
    good, bad = _token_counts(text)
    return bad > 0 and good >= 3


def _block_overlap(a: Block, b: Block) -> float:
    ix = max(0.0, min(a.x + a.w, b.x + b.w) - max(a.x, b.x))
    iy = max(0.0, min(a.y + a.h, b.y + b.h) - max(a.y, b.y))
    return ix * iy / max(1.0, min(a.w * a.h, b.w * b.h))


def _union_rect(a, b) -> tuple[int, int, int, int]:
    """İki (x, y, w, h) alanını birlikte kaplayan alan."""
    x0, y0 = min(a[0], b[0]), min(a[1], b[1])
    x1, y1 = max(a[0] + a[2], b[0] + b[2]), max(a[1] + a[3], b[1] + b[3])
    return int(x0), int(y0), int(x1 - x0), int(y1 - y0)


def _rect_overlap(a, b) -> float:
    """İki (x, y, w, h) alanının kesişiminin küçük olana oranı."""
    ix = max(0.0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
    return ix * iy / max(1.0, min(a[2] * a[3], b[2] * b[3]))


_NUM_IN_TEXT = re.compile(r"\d+(?:[.,]\d+)*%?")


def _numbers(text: str) -> collections.Counter:
    """Yazıdaki sayılar ("15%", "191.4", "10"). Başı sıfırlı "01" sayı değildir: "ol'" sözcüğünün bozuk okunuşu
    ("01' Eggie's" okunuşu "sayı geldi" sayılıp doğru şeridin yerine geçmişti)."""
    return collections.Counter(n.replace(".", "").replace(",", "")
                               for n in _NUM_IN_TEXT.findall(clean_ocr_text(text or ""))
                               if not (len(n) >= 2 and n[0] == "0" and n[1].isdigit()))


def _gained_numbers(new: str, old: str) -> bool:
    """Yeni okunuşta eskisinin bütün sayıları var, üstüne okunamamış bir sayı da geldi mi ("by and" -> "by 15% and")?
    Kalın sayıyı okuyamayan okumanın çevirisi ("bir miktar artırır") sayılı okunuş gelince düzelir."""
    n, o = _numbers(new), _numbers(old)
    return bool(n - o) and not (o - n) and text_score(new) >= text_score(old) - 1.0


def _shifted(a, b, lh: float) -> bool:
    """(x, y, w, h) alanı b, a'nın yalnızca kaymış hâli mi (dört kenarı da aşağı yukarı aynı kadar kaymış)? Yanına
    kırıntı karışınca ("Mater!, ...") yalnızca bir kenar uzar: o kayma değildir."""
    tol = max(2.0, 0.5 * lh)
    dx0, dx1 = b[0] - a[0], (b[0] + b[2]) - (a[0] + a[2])
    dy0, dy1 = b[1] - a[1], (b[1] + b[3]) - (a[1] + a[3])
    return abs(dx0 - dx1) <= tol and abs(dy0 - dy1) <= tol


def _area(r) -> float:
    return max(1.0, float(r[2]) * float(r[3]))


def _wide_runs(m: np.ndarray, n: int) -> np.ndarray:
    """İkili kare haritasında, yan yana en az n kareden oluşan yatay dizilerin kareleri (yazı satırı geniştir;
    kılıcın ucu, fenerin ışığı dar)."""
    rows, cols = m.shape
    out = np.zeros_like(m, dtype=bool)
    if cols < n:
        return out
    c = np.zeros((rows, cols + 1), np.int32)
    np.cumsum(m, axis=1, out=c[:, 1:])
    full = (c[:, n:] - c[:, :-n]) == n
    for k in range(n):
        out[:, k:k + full.shape[1]] |= full
    return out


def _along_row(seed: np.ndarray, cand: np.ndarray) -> np.ndarray:
    """cand'ın, seed'deki karelerle aynı satırda ve araya en çok bir boş kare girecek yakınlıkta (zincirleme) olanları."""
    cur = seed & ~cand
    out = np.zeros_like(cand)
    for _ in range(cand.shape[1]):
        near = np.zeros_like(cand)
        for n in (1, 2):
            near[:, n:] |= cur[:, :-n]
            near[:, :-n] |= cur[:, n:]
        new = near & cand & ~out
        if not new.any():
            break
        out |= new
        cur = cur | new
    return out


def _letters_only(text: str) -> str:
    """Yazının yalnızca harf ve rakamları, küçük harfle: noktalaması, kesme işareti ve boşluğu farklı iki okunuş
    aynı çıkar ("Ill warn you" / "I'll warn you..."; yeniden çevirmeye değmez)."""
    return "".join(ch for ch in (text or "").lower() if ch.isalnum())


class _ReadCounter(collections.Counter):
    """Hangi sayaçlarının okunduğunu da tutan sayaç (bkz. ScreenWorker._log_stats: adıyla yazılmayanlar ayrıca
    listelenir)."""

    def __init__(self, *args, **kwargs):
        self.read: set = set()
        super().__init__(*args, **kwargs)

    def __getitem__(self, key):
        self.read.add(key)
        return super().__getitem__(key)


# Sözcüğün ucundaki işaret → ekran okumanın onun yerine verebildiği harfler ("[chuckle]" → "[chuckleJ")
_MARK_AS_LETTER = {"]": "JIl1j", ")": "JIl1j", "[": "IlL1CE", "(": "IlL1Cc", "!": "Il1i", "|": "Il1"}


def _mark_read_as_letter(new: str, old: str) -> list[tuple[str, str]]:
    """İki okunuşun harfleri arasındaki TEK fark şu mu: new'de sözcüğün ucunda duran işaret (ayraç, ünlem) old'da
    benzediği harf olarak okunmuş ("[chuckle]" / "[chuckleJ")? Öyleyse o sözcükleri (old'daki, new'deki) çiftler
    hâlinde döndürür. Öteki sözcüklerde yalnızca noktalama ve harf boyu farkı olabilir; başka herhangi bir fark
    varsa (başka harf, eksik ya da fazla sözcük, işaret sözcüğün ortasında, işaret old'da) boş liste."""
    a, b = (old or "").split(), (new or "").split()
    if len(a) != len(b):
        return []
    pairs = []
    for x, y in zip(a, b):
        if _letters_only(x) == _letters_only(y):
            continue
        if len(x) != len(y):
            return []
        for i, (cx, cy) in enumerate(zip(x, y)):
            if cx == cy:
                continue
            if cx not in _MARK_AS_LETTER.get(cy, ""):
                return []
            if any(ch.isalnum() for ch in y[:i]) and any(ch.isalnum() for ch in y[i + 1:]):
                return []                          # işaret sözcüğün ortasında: kenardaki bir işaret değil
        pairs.append((x, y))
    return pairs


def _cluster_max(m: np.ndarray, win: int = 8) -> int:
    """İkili haritada win x win'lik bir pencereye düşen en çok piksel sayısı: dağınık tek tük piksel (kumlanma,
    kenar titremesi) küçük, bir harfin/rakamın değişmesi (bir arada birkaç piksel) büyük çıkar."""
    if not m.any():
        return 0
    h, w = m.shape
    c = np.zeros((h + 1, w + 1), np.int32)
    np.cumsum(np.cumsum(m, axis=0, dtype=np.int32), axis=1, out=c[1:, 1:])
    wh, ww = min(win, h), min(win, w)
    return int((c[wh:, ww:] - c[:-wh, ww:] - c[wh:, :-ww] + c[:-wh, :-ww]).max())


def _dilate(m: np.ndarray) -> np.ndarray:
    """İkili haritayı bir piksel genişletir (3x3): imza karşılaştırmasında 1 adımlık kayma sayılmaz."""
    o = m.copy()
    o[1:] |= m[:-1]
    o[:-1] |= m[1:]
    p = o.copy()
    p[:, 1:] |= o[:, :-1]
    p[:, :-1] |= o[:, 1:]
    return p


def _beside_alike(cur: np.ndarray, val: np.ndarray, tol: int) -> np.ndarray:
    """cur'daki bir kareye (çapraz dahil) komşu olup değeri (val) ondan en çok tol farklı olan kareler."""
    out = np.zeros_like(cur)
    ny, nx = cur.shape
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            if not dy and not dx:
                continue
            me = (slice(max(0, -dy), ny - max(0, dy)), slice(max(0, -dx), nx - max(0, dx)))
            nb = (slice(max(0, dy), ny - max(0, -dy)), slice(max(0, dx), nx - max(0, -dx)))
            out[me] |= cur[nb] & (np.abs(val[me] - val[nb]) <= tol)
    return out


def _same_text_nearby(old: dict, new: dict) -> bool:
    """Eski şerit, yeni şeritle aynı yazının başka bir okunuşu mu (yazısı ya da çevirisi aynı, hemen üstünde/altında)?
    Seçeneğin üstünde aynı çevirinin iri bir kopyası kalıyordu (ilk okumada simgeyle birlikte okunmuş satır)."""
    same = normalize_for_compare(old.get("translation", "")) == normalize_for_compare(new.get("translation", "")) \
        or similarity(normalize_for_compare(old.get("text", "")), normalize_for_compare(new.get("text", ""))) >= 0.9
    if not same:
        return False
    ox, oy, ow, oh = old["rect"]
    nx, ny, nw, nh = new["rect"]
    if ox >= nx + nw or nx >= ox + ow:
        return False
    lh = max(float(old.get("line_h") or oh or 1), float(new.get("line_h") or nh or 1), 1.0)
    return abs((oy + oh / 2) - (ny + nh / 2)) <= 2.5 * lh


def _merge_boxes(boxes) -> list[list[int]]:
    """Üst üste binen (x0, y0, x1, y1) kutuları birleştirir."""
    out = [list(b) for b in boxes]
    changed = True
    while changed:
        changed = False
        for i in range(len(out)):
            for j in range(i + 1, len(out)):
                a, b = out[i], out[j]
                if a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]:
                    out[i] = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
                    del out[j]
                    changed = True
                    break
            if changed:
                break
    return out


def _lines_json(lines) -> list:
    return [[str(ln.text), round(float(ln.x), 1), round(float(ln.y), 1), round(float(ln.w), 1), round(float(ln.h), 1),
             round(float(getattr(ln, "core", 0.0) or 0.0), 1)] for ln in lines]


def _box_has_text(box, blocks: list[Block], factor: float = 1.0, side: float = 128.0) -> bool:
    """Görüntüdeki (x0, y0, x1, y1) alanının satırında, yakınında (yanlarda side piksele kadar) düzgün bir yazı öbeği
    var mı? (öbekler factor ölçeğinde) Yazının yanındaki simge ya da resim (seçenek simgesi, dönen eşya) okunmuş
    yazının satırındaysa yazı okunmuş sayılır."""
    x0, y0, x1, y1 = (v * factor for v in box)
    m = side * factor
    return any(b.x < x1 + m and b.x + b.w > x0 - m and b.y < y1 and b.y + b.h > y0 and plausible_text(b.text)
               for b in blocks)


_WORD3 = re.compile(r"[^\W\d_]{3,}", re.UNICODE)     # en az üç harfli sözcük parçaları


def _drop_covered_rows(rows: list[OcrLine], model: set[int] | None = None, known=None) -> list[OcrLine]:
    """Aynı satırı kaplayan iki okunuştan kısa olanı atar. Satır modelle uzatılarak okununca, Windows'un o satırdan
    ayrı okuduğu parça ("TARRED" … "725 BURNING damage") uzun okunuşun içinde kalır; ikisi birden kalırsa yazı
    iki kez geçer. Aynı yeri aynı yazıyla kaplayan iki okunuştan biri kalır.

    model: bu okumada modelin okunuşuyla değişen satırların id()'leri; known: sözcük → bilinen İngilizce sözcük mü
    (sozcukler.known; yoksa None). Modelin okuduğu satırın içinde kalan, Windows'tan olduğu gibi gelen parçanın
    yazısı benzemese de, içinde bilinen bir sözcük yoksa atılır: model o yeri de okumuştur, parça Windows'un
    aynı yerdeki bozuk okunuşudur ("Comfort makes me s" yerine "tmåkeshn s"). Bilinen
    sözcük içeren parça kalır (model satırın sonunu okuyamamış olabilir)."""
    model = model or set()
    keep = [True] * len(rows)

    def junk(text: str) -> bool:
        return known is not None and not any(known(word) for word in _WORD3.findall(text.lower()))
    for i, a in enumerate(rows):
        if not keep[i]:
            continue
        for j, b in enumerate(rows):
            if i == j or not keep[j] or a.h <= 0 or b.h <= 0:
                continue
            if min(a.y + a.h, b.y + b.h) - max(a.y, b.y) < 0.6 * min(a.h, b.h):
                continue
            shared = min(a.x + a.w, b.x + b.w) - max(a.x, b.x)
            ta, tb = normalize_for_compare(a.text), normalize_for_compare(b.text)
            if ta == tb and j > i and shared >= 0.9 * max(a.w, b.w):
                keep[j] = False                            # aynı yer, aynı yazı (iki parça da satırın tamamına uzamış)
                continue
            if shared < 0.7 * b.w or b.w > a.w:
                continue                                   # b, a'nın içinde değil
            if len(tb) < len(ta) and (text_overlap(ta, tb) >= 0.7 or len(tb) <= 3
                                      or (id(a) in model and id(b) not in model and shared >= 0.95 * b.w
                                          and junk(b.text))):
                keep[j] = False
    return [ln for ln, k in zip(rows, keep) if k]


def _letters_at(text: str) -> tuple[str, list[int]]:
    """Yazının harf ve rakamları (küçük harf) ve her birinin yazıdaki yeri."""
    chars, pos = [], []
    for i, ch in enumerate(text):
        if ch.isalnum():
            chars.append(ch.lower())
            pos.append(i)
    return "".join(chars), pos


def _join_overlapping_rows(rows: list[OcrLine], model: set[int]) -> list[OcrLine]:
    """Aynı satırın, modelle uzatılarak okunmuş iki parçası üst üste biniyorsa tek satır yapar; ikisinin de okuduğu
    kısım bir kez yazılır.

    Windows parlak zemindeki altyazı satırını parçalar hâlinde okuyunca ("under", "a d half ofyhat", "ugh=mOre than
    half.") her parça yanındaki yazıya kadar uzatılıp modele verilir: soldaki "understand half of what he's talking
    about though", sağdaki "about though-more than half." okunur. İkisi de aradaki "about though"u içerdiği için satır
    "…talking about though about though-more than half." diye çevriliyordu (şerit bu
    yazıyla 7 saniye kaldı). model: bu okumada modelin okunuşuyla değişen satırların id()'leri (yalnızca onlara
    bakılır; Windows'un kendi kutuları üst üste binmez)."""
    rows = list(rows)
    model = set(model)
    again = True
    while again:
        again = False
        for i, a in enumerate(rows):
            for j, b in enumerate(rows):
                if i == j or (id(a) not in model and id(b) not in model) or a.h <= 0 or b.h <= 0:
                    continue
                if not (a.x < b.x and a.x + a.w < b.x + b.w):
                    continue                               # a solda başlamalı, b sağa taşmalı
                if min(a.y + a.h, b.y + b.h) - max(a.y, b.y) < 0.6 * min(a.h, b.h):
                    continue
                shared = a.x + a.w - b.x
                if shared <= 0.5 * min(a.h, b.h):
                    continue                               # yalnızca yan yanalar: merge_row_fragments birleştirir
                sa, pa = _letters_at(a.text)
                sb, pb = _letters_at(b.text)
                k = next((n for n in range(min(len(sa), len(sb)), 2, -1) if sa.endswith(sb[:n])), 0)
                expected = shared / (b.w / float(max(1, len(sb))))     # üst üste binen yerde beklenen harf sayısı
                if k < 3 or k < 0.4 * expected:
                    continue
                text = a.text[:pa[-1] + 1] + b.text[pb[k - 1] + 1:] if k < len(sb) else a.text
                y0, y1 = min(a.y, b.y), max(a.y + a.h, b.y + b.h)
                joined = OcrLine(text, a.x, y0, b.x + b.w - a.x, y1 - y0, a.core or b.core, b.dot)
                model.add(id(joined))
                rows[i] = joined
                del rows[j]
                again = True
                break
            if again:
                break
    return rows


_SENTENCE_END = frozenset(".!?…:\"”'’)]")
_WORD2 = re.compile(r"[^\W\d_]{2,}", re.UNICODE)       # en az iki harfli sözcük parçaları


def _sentence_rows(group: list[OcrLine]) -> bool:
    """Öbek cümle gibi mi (satırları modelle bir daha okunmaya değer mi)? Başlık, düğme ("SPC Buy"), tek sözcük,
    fiyat sırası, simge kırıntısı değildir."""
    text = join_lines(group)
    letters = len(_LETTER.findall(text))
    if letters < 4 or (len(text.split()) < 3 and not any(ch.isdigit() for ch in text)):
        return False
    return plausible_text(text) or _token_counts(text)[0] >= 2


_DIGIT_LIKE = frozenset("oO0123456789lIsSgGAcCqQzZbBD")


def _price_like(text: str) -> bool:
    """Sayı, fiyat ya da fiyatın yanlış okunuşu mu ("250", "150 @", "goo@", "soo @", "l,ooc": "1,000 [simge]")?
    Harfi yoktur ya da bütün harfleri rakama benzeyen harflerdir ve içinde rakam ya da çift sıfır ("oo") vardır."""
    t = (text or "").strip()
    if len(_LETTER.findall(t)) < 2 or _PRICE.match(t) or _FAKE_NUMBER.match(t):
        return True
    chars = [ch for ch in t if ch.isalnum()]
    return len(chars) <= 8 and all(ch in _DIGIT_LIKE for ch in chars) \
        and (any(ch.isdigit() for ch in chars) or "oo" in t.lower() or "00" in t)


def _stray_piece(text: str) -> bool:
    """Tek başına duran bu parça bir satırın kopuk kırıntısına mı benziyor (düğme, etiket, fiyat değil)? Bozuk
    okunmuş ya da küçük harfle başlayan parça ("be just what you're", "hough=mOre than half.", "oo") öyledir; fiyat
    ve sayı ("250", "150 @", "goo@": eşya hücrelerindeki fiyatlar açıklama satırlarıyla aynı hizadadır) değildir."""
    t = (text or "").strip()
    if _price_like(t) and t.lower() != "oo":
        return False
    first = next((ch for ch in t if ch.isalpha()), "")
    return not plausible_text(t) or looks_garbled(t) or first.islower()


def _row_pieces(ln: OcrLine, pieces: list[OcrLine]) -> list[OcrLine]:
    """OCR'ın o okumadaki parçalarından (birleştirilmeden önceki satırlar) bu satırın içinde kalanlar, soldan sağa."""
    return sorted((r for r in pieces if ln.x - 1 <= r.x + r.w / 2 <= ln.x + ln.w + 1
                   and ln.y - 1 <= r.y + r.h / 2 <= ln.y + ln.h + 1), key=lambda r: r.x)


def _pieced(ln: OcrLine, pieces: list[OcrLine]) -> bool:
    """Satır, aralarında bir yazı boyundan geniş boşluk olan parçalardan mı toplanmış? Boşlukta Windows'un okumadığı
    yazı vardır ("S" | "for every" | "of Max" | "missing.": "Speed for every 25% of Max Health missing.")."""
    core = max(4.0, _core_height(ln))
    inside = _row_pieces(ln, pieces)
    return any(b.x - (a.x + a.w) > core for a, b in zip(inside, inside[1:]))


def _lowercase_words(text: str) -> int:
    """Küçük harfle başlayan (en az iki harfli) sözcük sayısı. Cümlede çoktur; başlıkta ("Ring Of Phantom Pain",
    "Rock of Anguish") ve düğmede ("250 SPC Buy") yok ya da tektir."""
    return sum(1 for w in _WORD2.findall(text or "") if w[0].islower())


def _row_doubt(group: list[OcrLine], raw: list[OcrLine]) -> int | None:
    """Cümle öbeğinin Windows OCR'dan gelen satırlarının YERİ ya da BÜTÜNLÜĞÜ şüpheli mi? 0 (çok), 1, 2 (az); şüphe
    yoksa None. Şüpheli öbeğin satırları yazı bulucu modelle yeniden bulunur (bkz. ScreenWorker._find_rows).

    Örnek (parlak zemindeki altyazı): Windows satırı parça parça verdi ('the crys' | 'I he sells are
    like nothing live ever seen—might'), ikinci satırı hiç vermedi ("looking for."), seçeneğin kutusunu bir satır
    yukarıda ve iki kat uzun verdi ('I need to head out.' 48 piksel, yazısı 25). Belirtiler:
      0  okunuş bozuk (bozuk sözcük, anlamsız yazı); satırın kutusu yazısından çok uzun; satır aralıklı parçalardan
         toplanmış
      1  satırla aynı hizada, öbeğe girmemiş kopuk bir parça var
      2  cümle yarım: son satır cümle sonuyla bitmiyor (alt satır okunmamış olabilir) ya da ilk satır küçük harfle
         başlıyor (başı okunmamış olabilir). Yalnızca cümle gibi yazıda (en az iki sözcüğü küçük harfle başlayan):
         başlık ve düğme zaten noktayla bitmez.
    raw: OCR'ın o okumadaki bütün satırları (parçalar birleştirilmeden önce)."""
    rows = [ln for ln in group if (ln.text or "").strip() and ln.w > 0 and ln.h > 0]
    if not rows:
        return None
    text = join_lines(rows)
    if not plausible_text(text) or looks_garbled(text) or _token_counts(text)[1] > 0:
        return 0
    pieces = [r for r in raw if (r.text or "").strip() and r.w > 0 and r.h > 0]
    members: set[int] = set()
    for ln in rows:
        if ln.core >= 8 and ln.h > 1.6 * ln.core and len(ln.text.split()) >= 3:
            return 0
        members.update(id(r) for r in _row_pieces(ln, pieces))
        if _pieced(ln, pieces):
            return 0
    for ln in rows:
        core = max(4.0, _core_height(ln))
        for r in pieces:
            if id(r) in members or not _stray_piece(r.text):
                continue
            if min(ln.y + ln.h, r.y + r.h) - max(ln.y, r.y) < 0.6 * min(ln.h, r.h):
                continue
            cr = max(4.0, _core_height(r))
            if max(core, cr) / min(core, cr) > 1.4:
                continue
            if max(ln.x, r.x) - min(ln.x + ln.w, r.x + r.w) <= 45.0 * core:
                return 1
    if _lowercase_words(text) < 2:
        return None
    if rows[-1].text.rstrip()[-1:] not in _SENTENCE_END:
        return 2
    first = next((ch for ch in rows[0].text if ch.isalpha()), "")
    if first.islower():
        return 2
    return None


NEXT_ROW_WHITE = 170    # "altta yazı olabilir" derken: bütün renkleri bundan açık piksel
NEXT_ROW_SHARE = (0.01, 0.6)    # ... bandın en az / en çok bu kadarı öyle (boş zemin / dolu beyaz yüzey değil)


def _next_row_likely(group: list[OcrLine], arr: np.ndarray, f: float) -> bool:
    """Cümlesi biten TEK satırlık altyazının altında, okuyucunun hiç vermediği ikinci satır olabilir mi ("Take care of
    yourself out there." / "Don't be a stranger.")? Yalnızca dolduğu için bölünmüş olabilecek (uzun, cümle gibi) satırda
    ve hemen altındaki bandın ortasında beyaz pikseller varsa: altı boş olan altyazıda bulucu boşuna çalışmasın.
    f: okunan görüntünün ölçeği."""
    rows = [ln for ln in group if ln.w > 0 and ln.h > 0]
    if len(rows) != 1:
        return False
    ln = rows[0]
    if len(ln.text.split()) < RUNS_ON_WORDS or _lowercase_words(ln.text) < 2 \
            or ln.text.rstrip()[-1:] not in _SENTENCE_END:
        return False
    core = max(4.0, _core_height(ln)) / f
    mid, bottom = (ln.x + ln.w / 2) / f, (ln.y + ln.h) / f
    y0, y1 = max(0, int(bottom + 0.1 * core)), int(bottom + 1.5 * core)
    x0, x1 = max(0, int(mid - 2.5 * core)), int(mid + 2.5 * core)
    band = arr[y0:y1, x0:x1, :3]
    if band.shape[0] < 4 or band.shape[1] < 8:
        return False
    share = float((band.min(axis=2) >= NEXT_ROW_WHITE).mean())
    return NEXT_ROW_SHARE[0] <= share <= NEXT_ROW_SHARE[1]


def _unknown_words(text: str, known) -> int:
    """Yazıdaki bilinmeyen sözcük sayısı (en az iki harfli, yalnızca harften oluşan sözcüklerden)."""
    count = 0
    for raw in satir_oku._WORD_SPLIT.split(text or ""):
        word = raw.strip(satir_oku._STRIP + "…").replace("’", "'").lower()
        if len(word) >= 2 and word.replace("'", "").isalpha():
            count += not known(word)
    return count


def _better_reading(win: str, new: str, known) -> bool:
    """Bulucunun kutusundan gelen okunuş (new: satıra yazılacak son hâli), Windows'un DÜZGÜN görünen okunuşundan
    (win) iyi mi?

    Windows'un okunuşu düzgün görünse de yanlış olabilir: sözcük düşürür ("…in a long while It anything like home":
    "that's felt" yok), harf değiştirir ("comfortable ina lace with"), kalın sayıyı okumaz ("gain Movement Speed":
    "gain 15% Movement Speed"). Bulucunun kutusundan gelen de yanılabilir ("Good ones, too." yerine "Cood ones,
    too"). Hakem sözcük listesidir:
      - bilinmeyen sözcüğü daha az olan iyidir;
      - eşitse yenisi, Windows'un harflerini içerip en az iki harf/rakam uzunsa (düşen sözcük, okunamayan sayı
        geldi) iyidir;
      - yoksa Windows'unki kalır (o satır eskisi gibi Windows'un kutusundan okunur).
    known yoksa (liste yok ya da kapalı) yalnızca son kural, o da yalnızca rakam eklendiyse."""
    a, b = satir_oku._plain(win), satir_oku._plain(new)
    if not b:
        return False
    if known is not None:
        mine, theirs = _unknown_words(new, known), _unknown_words(win, known)
        if mine != theirs:
            return mine < theirs
    if len(b) < len(a) + 2:
        return False
    covered = sum(m.size for m in difflib.SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks())
    if covered < 0.9 * len(a):
        return False
    return known is not None or sum(ch.isdigit() for ch in b) > sum(ch.isdigit() for ch in a)


def _merge_windows(wins: list[dict]) -> list[dict]:
    """Üst üste binen arama pencerelerini birleştirir: {"box": [x0, y0, x1, y1], "groups": [...], "core": en küçük
    yazı boyu, "doubt": en büyük şüphe (en küçük sayı)}. Aynı altyazının ayrı öbeklere düşmüş parçaları ve alt alta
    seçenekler tek pencerede, tek seferde aranır."""
    out = [dict(w, box=list(w["box"]), groups=list(w["groups"])) for w in wins]
    again = True
    while again:
        again = False
        for i in range(len(out)):
            for j in range(i + 1, len(out)):
                a, b = out[i]["box"], out[j]["box"]
                iy = min(a[3], b[3]) - max(a[1], b[1])
                if a[0] < b[2] and b[0] < a[2] and iy >= 0.3 * min(a[3] - a[1], b[3] - b[1]):
                    out[i] = {"box": [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])],
                              "groups": out[i]["groups"] + out[j]["groups"],
                              "core": min(out[i]["core"], out[j]["core"]),
                              "doubt": min(out[i]["doubt"], out[j]["doubt"])}
                    del out[j]
                    again = True
                    break
            if again:
                break
    return out


def pick_better_blocks(primary: list[Block], alternative: list[Block], merge=None) -> list[Block]:
    """İki okumayı birleştirir: aynı yerdeki yazılardan daha düzgün okunanı kalır; yalnızca ikinci okumada
    çıkan düzgün yazılar da eklenir. merge (sozcukler.pick_known): aynı yerdeki AYNI yazının iki okunuşundan
    kalan, ötekinin bilinen sözcükleriyle düzeltilir ("…are like nothing… wooking for." + "…Jike… looking for.")."""
    def merged(winner: Block, loser: Block) -> None:
        if merge is None or not winner.text or not loser.text:
            return
        a, b = _letters_only(winner.text), _letters_only(loser.text)
        if a and b and difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() >= 0.7:
            winner.text = merge(winner.text, loser.text)

    result = list(primary)
    shaky = [b for b in result if b.shaky]
    if shaky and alternative:
        # İlk okumada yeri güvenilmez çıkan öbek (kutusu yazıdan çok uzun satır) ve hemen yanındaki parçalar: ikinci
        # okumada aynı yazı varsa onunki geçer (örnek: diyalog seçenekleri ilk okumada bir alt seçeneğin yerinde,
        # birleşik ya da bölük ("I had some" | "questions") okunmuştu; beyaz yazı okumasında doğru yerde ve ayrıydı)
        alts = [(normalize_for_compare(a.text), a) for a in alternative if plausible_text(a.text)]

        def near_shaky(b: Block) -> bool:
            return any(abs((b.y + b.h / 2) - (s.y + s.h / 2)) <= 4 * s.h
                       and b.x < s.x + s.w + 2 * s.h and b.x + b.w > s.x - 2 * s.h for s in shaky)

        def has_better(b: Block) -> bool:
            nb = normalize_for_compare(b.text)
            holders = [a for na, a in alts if text_overlap(na, nb) >= 0.6]
            return bool(holders) and (b.shaky or not any(_block_overlap(b, a) > 0.3 for a in holders))
        result = [b for b in result if not ((b.shaky or near_shaky(b)) and has_better(b))]
    for alt in alternative:
        hits = [b for b in result if _block_overlap(b, alt) > 0.3]
        score = text_score(alt.text)
        if not hits:
            if score >= 2:
                result.append(alt)
            continue
        if score > sum(text_score(b.text) for b in hits) - 2.0 * (len(hits) - 1):   # parçalı okuma eksi puan
            result = [b for b in result if all(b is not h for h in hits)] + [alt]
            if len(hits) == 1:
                merged(alt, hits[0])
        elif len(hits) == 1:
            merged(hits[0], alt)
    result.sort(key=lambda b: (round(b.y), b.x))
    return result


def split_line_words(words) -> list[OcrLine]:
    """Bir OCR satırının sözcüklerini, aralarında büyük boşluk olan yerlerden ayrı satırlara böler.

    Windows OCR aynı hizadaki ayrı öğeleri (sol paneldeki "ARMOR", ortadaki açıklama cümlesi, sağdaki "Vigor") tek
    satır sayabiliyor: hepsi tek cümle gibi çevrilince anlamsızlaşıyor, şerit de ekranın bir ucundan öbürüne
    uzayıp yazının üstüne oturmuyordu. words: [(metin, x, y, w, h)] soldan sağa."""
    out: list[OcrLine] = []
    cur: list = []
    words = list(words)

    def flush() -> None:
        if cur:
            x0 = min(w[1] for w in cur)
            y0 = min(w[2] for w in cur)
            x1 = max(w[1] + w[3] for w in cur)
            y1 = max(w[2] + w[4] for w in cur)
            out.append(OcrLine(" ".join(str(w[0]) for w in cur), x0, y0, x1 - x0, y1 - y0, words_core(cur)))
            cur.clear()

    def other_size(rest: list) -> bool:
        """Soldaki ve sağdaki yazı belirgin başka boyda mı, biri de kısa bir etiket mi (en çok iki sözcük)? Örnek:
        Windows OCR "Buy" sekmesini, hemen yanından geçen açıklamanın son satırıyla tek satır verdi ("Buy by
        25% for 10s.", "Buy over 10s."); "10 saniye boyunca %25 oranında satın alın" diye çevrildi."""
        if min(len(cur), len(rest)) > 2:
            return False
        a, b = words_core(cur), words_core(rest)
        return min(a, b) > 0 and max(a, b) / min(a, b) >= 1.2

    for i, word in enumerate(words):
        if cur:
            prev = cur[-1]
            gap = word[1] - (prev[1] + prev[3])
            hmax = max(prev[4], word[4], 1.0)
            # sözcük arası ~0,3 harf boyu; sütun arası çok daha geniş. Yandaki büyük harfli etiket de ayrılır.
            if gap > 2.5 * hmax or _label_then_sentence(str(prev[0]), prev[4], str(word[0]), gap):
                flush()
            elif gap > 1.1 * hmax and _missing_number_between(" ".join(str(w[0]) for w in cur), str(word[0])):
                flush()   # okunamamış kalın sayının boşluğu ("for" … "after"): ayrıca okunabilsin (satır yine birleşir)
            elif gap > 0.9 * hmax and other_size(words[i:]):
                flush()   # başka boyda yazılmış komşu öğe (sekme başlığı | cümle): satır yeniden birleşmez
        cur.append(word)
    flush()
    return out


# satır sonundaki boşluk için: düz yazıda satır sonuna sık düşen "to", "for" yok ("I'm happy to" / "help.")
_TRAIL_NUMBER = frozenset(("by", "over", "every", "lasts", "last", "per"))
_GAP_NUMBER = re.compile(r"^[(+\-]?[0-9IlO]*[0-9][0-9IlO]*(?:[.,][0-9IlO]+)?(?:%|96)?(?:[smhx]|sec)?[.,;:)]?$")


def _number_gaps(lines: list[OcrLine], width: float) -> list[tuple]:
    """Satırların arasında ya da sonunda okunamamış kalın sayının olabileceği boşluklar: [(x0, y0, x1, y1, yazı boyu,
    satır sonunda mı)]. Windows OCR açıklamanın içindeki kalın sayıyı ("15%", "25%", "5s") çoğu zaman hiç okumuyor,
    satırı orada bölüyor: "Increases FIRE damage by" … "and FIRE". Aynı hizadaki iki parça arasında bir sözcükten geniş
    boşluk varsa ve sol parça sayıdan önce gelen bir sözcükle bitiyorsa ya da satır öyle bir sözcükle bitiyorsa
    ("All damage dealt is increased by" | satır sonu) orası sayı adayıdır."""
    items = [ln for ln in lines if (ln.text or "").strip() and ln.h > 0 and ln.w > 0]
    out = []
    for a in items:
        ca = _core_height(a)
        if ca <= 0:
            continue
        right = None
        for b in items:
            if b is a or b.x < a.x + a.w - 0.3 * ca:
                continue
            lo, hi = min(a.h, b.h), max(a.h, b.h)
            if min(a.y + a.h, b.y + b.h) - max(a.y, b.y) < 0.6 * lo or hi / max(lo, 1.0) > 1.6:
                continue                                   # aynı satırda değil
            if right is None or b.x < right.x:
                right = b
        if right is not None:
            gap = right.x - (a.x + a.w)
            core = max(ca, _core_height(right))
            if 0.9 * core <= gap <= 4.5 * core and _missing_number_between(a.text, right.text):
                out.append((a.x + a.w, min(a.y, right.y), right.x, max(a.y + a.h, right.y + right.h), core, False))
            continue
        words = (a.text or "").split()
        if len(words) >= 2 and words[-1].lower().strip(",;") in _TRAIL_NUMBER:
            # sayı alt satıra geçmişse ("… Lasts" / "60s.") satır sonu aday değil
            below = [b for b in items if b is not a and abs(b.x - a.x) <= 1.5 * ca
                     and a.y + a.h - 0.3 * ca <= b.y <= a.y + a.h + 1.2 * ca]
            if any(_GAP_NUMBER.match((b.text or "").split()[0]) for b in below if (b.text or "").split()):
                continue
            x0 = a.x + a.w
            x1 = min(float(width), x0 + 4.0 * ca)
            if x1 - x0 >= 1.2 * ca:
                out.append((x0, a.y, x1, a.y + a.h, ca, True))
    out.sort(key=lambda g: (round(g[1]), g[0]))
    return out


def _gap_tokens(text: str, trailing: bool) -> str:
    """Boşluğun ayrıca okunmasından satıra eklenecek kısım: yalnızca sayılar ("15%", "1596", "5s", "20."); satır
    sonundaysa sayıdan sonra gelen bir-iki sözcük de ("200%. All"). Yandaki sözcükten kırıntı ("y", "an") alınmaz."""
    kept: list[str] = []
    words = 0
    for tok in (text or "").split():
        if _GAP_NUMBER.match(tok):
            kept.append(tok)
        elif trailing and kept and words < 2 and tok.isalpha() and len(tok) >= 2:
            kept.append(tok)
            words += 1
        elif kept:
            break
    return " ".join(kept)


def color_text_bgra(bgra: bytes, w: int, h: int, block: int = 32, dark: int = 60) -> bytes:
    """Koyu zemindeki renkli yazıyı (kırmızı "BLEEDING", mor "CURSE") gri ve beyaz yazı kadar belirgin yapar.

    OCR görüntüyü griye çevirirken renkli sözcükler soluk kalıyor (mor yazı neredeyse kayboluyor), cümle o
    sözcükte bölünüyor ya da sözcük düşüyordu. Zemini koyu olan yerlerde (eşya kutusu, menü, karanlık sahne) her
    piksel en parlak renk kanalıyla gri yapılır; açık ya da renkli zeminde (gökyüzü, ateş) görüntü olduğu gibi
    kalır (orada bu yöntem beyaz yazıyı zeminle aynı parlaklığa getirirdi)."""
    if w <= 0 or h <= 0:
        return bgra
    arr = np.frombuffer(bgra, dtype=np.uint8).reshape(h, w, 4)
    mx = np.maximum(np.maximum(arr[..., 0], arr[..., 1]), arr[..., 2])
    s = 4                                               # zemin tahmini için her 4. piksel yeter
    k = block // s
    samp = mx[::s, ::s]
    sh, sw = samp.shape
    ny, nx = -(-sh // k), -(-sw // k)
    pad = np.full((ny * k, nx * k), 255, dtype=np.uint8)
    pad[:sh, :sw] = samp
    cells = pad.reshape(ny, k, nx, k).transpose(0, 2, 1, 3).reshape(ny, nx, k * k)
    q = (k * k) // 4
    background = np.partition(cells, q, axis=2)[..., q]   # karedeki piksellerin en koyu çeyreği: zemin
    dark_cells = background <= dark
    if not dark_cells.any():
        return bgra
    mask = np.repeat(np.repeat(dark_cells, block, axis=0), block, axis=1)[:h, :w]
    out = arr.copy()
    np.copyto(out[..., :3], mx[..., None], where=mask[..., None])
    return out.tobytes()


def whiteness_bgra(bgra: bytes, w: int, h: int) -> bytes:
    """Beyaz ve açık gri yazıyı öne çıkaran görüntü: renkli ya da parlak zemin (ör. kırmızı ışıktaki karakter)
    silinir, yazı beyaz zemine siyah düşer. Altyazı karmaşık bir sahnenin üstündeyse OCR böyle daha iyi okur."""
    arr = np.frombuffer(bgra, dtype=np.uint8).reshape(h, w, 4)
    m = arr[..., :3].min(axis=2).astype(np.int16)
    v = 255 - np.clip((m - 110) * 2.2, 0, 255).astype(np.uint8)
    out = np.empty((h, w, 4), dtype=np.uint8)
    out[..., 0] = v
    out[..., 1] = v
    out[..., 2] = v
    out[..., 3] = 255
    return out.tobytes()


def normalize_for_compare(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip().lower()


def text_overlap(a: str, b: str) -> float:
    """Kısa olan yazının ne kadarı uzun olanın içinde aynı sırayla geçiyor (yarım ya da bölünmüş okuma)?"""
    if not a or not b:
        return 0.0
    if min(len(a), len(b)) < 4:
        return 1.0 if a == b else 0.0
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    same = sum(m.size for m in matcher.get_matching_blocks() if m.size >= 4)   # rastgele harf eşleşmeleri sayılmaz
    return same / float(min(len(a), len(b)))


def similarity(a: str, b: str) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def upscale_bgra(bgra: bytes, w: int, h: int, factor: int = 2) -> tuple[bytes, int, int]:
    try:
        from PIL import Image
        img = Image.frombuffer("RGBA", (w, h), bgra, "raw", "BGRA", 0, 1)
        img = img.resize((w * factor, h * factor), Image.BICUBIC)
        return img.tobytes("raw", "BGRA"), w * factor, h * factor
    except Exception:
        arr = np.frombuffer(bgra, dtype=np.uint8).reshape(h, w, 4)
        arr = np.repeat(np.repeat(arr, factor, axis=0), factor, axis=1)
        return arr.tobytes(), w * factor, h * factor


def downscale_bgra(bgra: bytes, w: int, h: int, max_dim: int) -> tuple[bytes, int, int]:
    """Görüntüyü uzun kenarı max_dim olacak şekilde küçültür (Windows OCR'ın sınırı; ör. 4K ekran)."""
    scale = max_dim / float(max(w, h))
    nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
    try:
        from PIL import Image
        img = Image.frombuffer("RGBA", (w, h), bgra, "raw", "BGRA", 0, 1)
        img = img.resize((nw, nh), Image.LANCZOS)
        return img.tobytes("raw", "BGRA"), nw, nh
    except Exception:
        arr = np.frombuffer(bgra, dtype=np.uint8).reshape(h, w, 4)
        ys = (np.arange(nh) * (h / nh)).astype(int)
        xs = (np.arange(nw) * (w / nw)).astype(int)
        return np.ascontiguousarray(arr[ys][:, xs]).tobytes(), nw, nh


def is_black(bgra: bytes, w: int, h: int) -> bool:
    """Yakalanan görüntü simsiyah mı? (Özel tam ekrandaki oyunlar bazı yakalama yollarında böyle gelir.)"""
    if not bgra or w <= 0 or h <= 0:
        return True
    arr = np.frombuffer(bgra, dtype=np.uint8)
    px = arr[: (arr.size // 4) * 4].reshape(-1, 4)[:, :3]
    if px.size == 0:
        return True
    step = max(1, px.shape[0] // 20000)
    return int(px[::step].max()) <= 6


def is_black_array(arr: np.ndarray) -> bool:
    if arr is None or arr.size == 0:
        return True
    step = max(1, int((arr.shape[0] * arr.shape[1] / 20000) ** 0.5))
    return int(arr[::step, ::step, :3].max()) <= 6


def _import_dxcam():
    """dxcam'ı yükler. dxcam'ın kullandığı comtypes, ilk yüklendiği iş parçacığında COM'u kendi kipinde (STA) açar.
    Ekran iş parçacığını Windows OCR daha önce MTA açtığı için yükleme "İş parçacığı modu kurulduktan sonra
    değiştirilemez" (RPC_E_CHANGED_MODE) hatasıyla düşüyordu: hızlı yakalama (DXGI) hiç kullanılamıyor, canlı çeviri
    GDI ile saniyede bir bakıyordu (altyazılar geç geliyor, kısa olanlar kaçıyordu). comtypes'a aynı kip (MTA)
    söylenir; DXGI her iş parçacığından kullanılabilir."""
    import sys
    if "comtypes" not in sys.modules:
        sys.coinit_flags = 0   # COINIT_MULTITHREADED
    import dxcam
    return dxcam


class ScreenGrabber:
    """Ekran görüntüsü. Canlı çeviride, olabiliyorsa WGC (yardımcı süreç: bkz. yakala_wgc; FPS sayacını düşürmez);
    değilse DXGI masaüstü çoğaltma (dxcam; tam ekran oyunları da yakalar), o da olmazsa GDI (mss). Her iş parçacığı
    kendi nesnesini kullanmalı.

    backend: "auto" (canlı çeviride Windows 11'de WGC, olmazsa DXGI, o da olmazsa GDI) | "wgc" (WGC, Windows 10'da da:
    ekranın çevresine sarı çerçeve çizilir) | "dxgi" (eski yol) | "gdi". wgc=False: "auto" WGC'yi denemez.

    WGC yalnızca canlı çeviri sürerken (live_mode) ve yalnızca ana ekran için kullanılır. Yardımcı süreç hazır olana
    dek (1-3 sn), hazır olamazsa, yanıt vermezse ya da kapanırsa yakalama kendiliğinden DXGI ile sürer: WGC yolu
    bozulursa canlı çeviri durmamalı."""

    WGC_RESTART_AFTER_S = 60.0   # bu kadar sorunsuz çalıştıktan sonra koparsa yeniden açılır (hemen kopan bırakılır)
    WGC_RESTARTS = 2             # ... en çok bu kadar kez

    def __init__(self, backend: str = "auto", hold: bool = False, wgc: bool = True, wgc_factory=None,
                 wgc_full_speed: bool = True):
        self.backend = (backend or "auto").lower()
        self.wgc_allowed = bool(wgc)
        self.wgc_full_speed = bool(wgc_full_speed)   # yardımcı süreç normal öncelikte, kısıtlamasız çalışsın
        self.wgc_factory = wgc_factory     # (size=(en, boy)) -> yakala_wgc.WgcCapture benzeri; None: gerçeği
        self._wgc = None                   # yardımcı süreç ucu (açılıyor ya da hazır)
        self._wgc_live = False             # canlı çeviri sürüyor: WGC istenir
        self._wgc_first = False            # hazır olduktan sonraki ilk kare bekleniyor (devir denetimi)
        self._wgc_since = 0.0              # WGC'nin kare vermeye başladığı an (0: vermiyor)
        self._wgc_restarts = 0
        self._dx_bright: bool | None = None   # devir denetimi: süreç açılırken DXGI karesinde görüntü var mıydı
        self.wgc_off = ""                  # bu oturumda WGC'den vazgeçildi: neden (boş: vazgeçilmedi)
        self.wgc_text = ""                 # hazır olan sürecin özeti (günlük ve tanılama için)
        self.wgc_counts = collections.Counter()   # rapor için: "açılış", "kopma", "vazgeçme"
        self.wgc_last: dict = {}           # son kapanan sürecin sayıları (bkz. WgcCapture.summary)
        self.last_backend: str | None = None
        self.own_rects = winutil.own_window_rects     # kendi pencerelerimizin yeri; denemede değiştirilir
        self.ignored = lambda: ()          # kullanıcının seçtiği okunmayacak yerler: [(x, y, genişlik, yükseklik)]
        self._own: list = []
        self._own_t = -1e9
        self.own_masked = 0                # ... kaç kez bir pencerenin altı dolduruldu (tanı için)
        self._own_on = False               # ... şu an okunan yerin bir kısmı kapatılıyor mu (günlük için)
        self._own_told = -1e9              # ... günlüğe en son ne zaman yazıldı
        self._local = threading.local()
        self._dx = None
        self._dx_errors = 0
        self._dx_disabled = False
        # DXGI'da kareyi bir sonraki bakışa kadar elde tut (bkz. _hold_frame). hold_active: kurulabildi mi
        # (None: henüz yakalama açılmadı).
        self.hold = bool(hold)
        self.hold_active: bool | None = None
        # Performans raporu için: Windows'un ekrana çizdiği kareler (DXGI her yakalamada, bir öncekinden beri kaç
        # kare biriktiğini bildirir) ve yakalama sayısı. dxcam'ın eski sürümleri bildirmez: o zaman sayılmaz.
        self.frames_total = 0
        self.grabs_total = 0
        self.frames_supported: bool | None = None

    def frame_counters(self) -> tuple[int, int] | None:
        """(ekrana gelen toplam kare, toplam yakalama); kare sayısı öğrenilemiyorsa None."""
        return (self.frames_total, self.grabs_total) if self.frames_supported else None

    def _count_frames(self) -> None:
        dup = getattr(self._dx, "_duplicator", None)
        acc = getattr(dup, "accumulated_frames", None)
        if not isinstance(acc, int):
            self.frames_supported = False
            return
        self.frames_supported = True
        self.grabs_total += 1
        if getattr(dup, "updated", True) and acc > 0:
            self.frames_total += acc

    @staticmethod
    def _primary_size() -> tuple[int, int] | None:
        try:
            import ctypes
            user32 = ctypes.windll.user32
            return int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))
        except Exception:
            return None

    def release(self) -> None:
        """DXGI yakalamayı kapatır. Açık kaldıkça Windows oyunu tam ekranın hızlı modundan çıkarabilir;
        tek seferlik okumalardan sonra hemen kapatılır. WGC oturumu da kapanır (süreci bekler: bir sonraki
        bakışta ~0,2 sn'de yeniden açılır)."""
        self._release_dx()
        if self._wgc is not None and self._wgc_since:
            try:
                self._wgc.idle()
            except Exception as exc:  # noqa: BLE001 — süreç yanıt vermiyor: bırakılır, yakalama DXGI ile sürer
                self._wgc_failed(str(exc))

    def close(self) -> None:
        """Çağıran iş parçacığının bütün yakalama kaynaklarını bırakır: DXGI oturumu, GDI bağlamı ve WGC yardımcı
        süreci (iş parçacığı bitecekse; FPS deneyi her adımda yeni bir yakalayıcı açıp kapatır)."""
        self._wgc_stop()
        self._release_dx()
        sct = getattr(self._local, "sct", None)
        if sct is not None:
            self._local.sct = None
            try:
                sct.close()
            except Exception:
                log.debug("GDI yakalama bağlamı kapatılamadı", exc_info=True)

    # --- WGC (yardımcı süreç) ---------------------------------------------------------------------------------
    def live_mode(self, on: bool) -> None:
        """Canlı çeviri başladı/bitti. Başlayınca (ayar ve Windows sürümü uygunsa) WGC yardımcı süreci açılmaya
        başlar. Bitince süreç KAPANMAZ, yalnızca oturumu kapanır (bkz. release): canlı çeviri yeniden açılınca
        1-3 saniyelik açılış (ve o sırada DXGI) yaşanmaz. Süreç program kapanırken (close) ya da ayardan kapatılınca
        kapanır. Tek seferlik okumalar süreci açmaz ve kullanmaz."""
        self._wgc_live = bool(on)
        if not on:
            return
        if self._wgc is not None and not self._wgc.alive():
            self._wgc_stop()                      # (beklerken kapanmış: yenisi açılır)
        if self._wgc is None and self._wgc_wanted():
            self._wgc_start()

    def set_wgc(self, allowed: bool) -> None:
        """Ayar değişti ("yeni yakalama yöntemi" kutusu): kapatılınca süreç kapanır, açılınca yeniden denenir."""
        self.wgc_allowed = bool(allowed)
        if not allowed:
            self._wgc_stop()
            return
        self.wgc_off, self._wgc_restarts = "", 0
        if self._wgc_live and self._wgc is None and self._wgc_wanted():
            self._wgc_start()

    def wgc_active(self) -> bool:
        """Kareler şu an WGC'den mi geliyor?"""
        return self._wgc is not None and bool(self._wgc_since)

    def wgc_pid(self) -> int:
        """WGC yardımcı sürecinin kimliği (performans raporu onun işlemci ve belleğini de ölçer); yoksa 0. Ölçüm iş
        parçacığından çağrılır: yalnızca okur."""
        cap = self._wgc
        try:
            return int(cap.pid()) if cap is not None else 0
        except Exception:  # noqa: BLE001 — ölçüm için; yakalamayı etkilememeli
            return 0

    def wgc_totals(self):
        """(kaçıncı yardımcı süreç, açılışından beri sayıları: bkz. WgcCapture.totals) ya da None (süreç yok)."""
        cap = self._wgc
        if cap is None:
            return None
        try:
            return int(self.wgc_counts["açılış"]), dict(cap.totals())
        except Exception:  # noqa: BLE001
            return None

    def distrust(self, reason: str) -> None:
        """WGC karelerinde olmaması gereken bir şey görüldü (programın kendi çeviri şeritleri): bu oturumda
        WGC'den vazgeçilir."""
        if self._wgc is not None:
            self._wgc_give_up(reason)

    def _wgc_wanted(self) -> bool:
        if self.wgc_off or self.backend not in ("auto", "wgc"):
            return False
        if self.backend == "auto" and not (self.wgc_allowed and yakala_wgc.supported()):
            return False
        return yakala_wgc.installed()

    def _wgc_possible(self, x: int, y: int, w: int, h: int) -> bool:
        cap = self._wgc
        return cap is not None and x >= 0 and y >= 0 and x + w <= cap.width and y + h <= cap.height

    def _wgc_start(self) -> None:
        size = self._primary_size()
        if not size:
            return
        try:
            if self.wgc_factory is not None:
                cap = self.wgc_factory(size=size)
            else:
                cap = yakala_wgc.WgcCapture(size=size, full_speed=self.wgc_full_speed)
            cap.start()
        except Exception as exc:  # noqa: BLE001 — süreç açılamadı: eski yol
            self._wgc_give_up(f"başlatılamadı: {exc}")
            return
        self._wgc, self._wgc_first, self._wgc_since, self._dx_bright = cap, True, 0.0, None
        self.wgc_counts["açılış"] += 1
        log.info("Ekran yakalama: WGC yardımcı süreci açılıyor (hazır olana dek eski yöntem)")

    def _wgc_stop(self) -> None:
        cap, self._wgc = self._wgc, None
        self._wgc_since, self._wgc_first = 0.0, False
        if cap is not None and self.frames_supported is False:
            self.frames_supported = None          # (DXGI'ya dönülürse ekrana gelen kare yeniden sayılır)
        if cap is not None:
            try:
                self.wgc_last = dict(cap.summary())
                cap.stop()
            except Exception:
                log.debug("WGC yardımcı süreci kapatılamadı", exc_info=True)
            last = self.wgc_last
            if last.get("bakis"):
                detail = yakala_wgc.breakdown_text(last.get("parca"), float(last.get("cpu_ms") or 0.0),
                                                   float(last.get("hata") or 0.0), last.get("cekirdek"))
                log.info("Ekran yakalama: WGC kapandı (%d bakış, bakış başına %.1f ms, bunun %.1f ms'si yardımcı "
                         "süreçte; %d karede ekran değişmemişti, kare başına %.1f kopya%s)",
                         last["bakis"], float(last.get("ms") or 0.0), float(last.get("surec_ms") or 0.0),
                         int(last.get("eski") or 0),
                         float(last.get("kopya") or 0) / max(1, int(last.get("kare") or 0)),
                         "; yardımcı süreçte: " + detail if detail else "")

    def _wgc_give_up(self, reason: str) -> None:
        self._wgc_stop()
        self.wgc_off = str(reason or "bilinmeyen neden")
        self.wgc_counts["vazgeçme"] += 1
        log.warning("Ekran yakalama: WGC kullanılamıyor (%s); bu oturumda eski yöntemle (DXGI) sürüyor", self.wgc_off)

    def _wgc_failed(self, reason: str) -> None:
        """Süreç açılamadı, yanıt vermedi ya da kapandı. Uzun süre sorunsuz çalıştıktan sonra koptuysa (ekran kipi
        değişti, oyun yeniden açıldı) yeniden açılır; hemen kopuyorsa bu oturumda bırakılır."""
        worked = self._wgc_since and time.monotonic() - self._wgc_since >= self.WGC_RESTART_AFTER_S
        self.wgc_counts["kopma"] += 1
        if worked and self._wgc_restarts < self.WGC_RESTARTS:
            self._wgc_restarts += 1
            self._wgc_stop()
            log.warning("Ekran yakalama: WGC koptu (%s); yeniden açılıyor (o zamana dek eski yöntem)", reason)
            if self._wgc_wanted():
                self._wgc_start()
            return
        self._wgc_give_up(reason)

    def _wgc_frame(self, x: int, y: int, w: int, h: int, fresh_only: bool):
        """WGC'den kare. Döner: (WGC yanıtladı mı, dizi ya da None). Yanıtlamadıysa çağıran eski yolla yakalar."""
        cap = self._wgc
        if cap is None or not self._wgc_live:
            return False, None
        state = cap.poll()
        if state == "starting":
            return False, None
        if state != "ready":
            self._wgc_failed(cap.error or "yardımcı süreç açılamadı")
            return False, None
        if not self._wgc_possible(x, y, w, h):
            return False, None                    # ana ekranın dışı (yan ekran): eski yol
        try:
            arr = cap.grab(x, y, w, h, fresh_only)
        except Exception as exc:  # noqa: BLE001 — WgcError ya da beklenmeyen: süreç bırakılır, yakalama sürer
            self._wgc_failed(str(exc))
            return False, None
        if self._wgc_first and arr is not None:
            # Devir: sürecin ilk karesi. Simsiyahsa ve az önce DXGI görüntü veriyorduysa WGC bu ekranı yakalayamıyor
            # demektir (korumalı içerik, gerçek tam ekran): vazgeçilir.
            if self._dx_bright and int(arr[::16, ::16, :3].max()) <= 8:
                self._wgc_give_up("görüntü simsiyah geliyor (eski yöntemde görüntü vardı)")
                return False, None
            self._wgc_first = False
            self._wgc_since = time.monotonic()
            self._release_dx()                    # iki yakalama bir arada sürmesin: FPS sayacını düşüren DXGI'ydı
            self.wgc_text = cap.describe()
            self.frames_supported = False         # (ekrana gelen kare sayısı WGC'de ölçülmez)
            log.info("Ekran yakalama: WGC (%s)", self.wgc_text)
        if not self._wgc_since:
            return False, None                    # (ilk kare henüz gelmedi: eski yol)
        if self._dx is not None:
            self._release_dx()                    # (arada tek seferlik bir okuma DXGI'yı açmış: açık kalmasın)
        self.last_backend = "WGC"
        return True, arr

    def _release_dx(self) -> None:
        try:
            if self._dx is not None:
                self._dx.release()
        except Exception:
            pass
        self._dx = None
        self.hold_active = None

    def _dxgi_possible(self, x: int, y: int, w: int, h: int) -> bool:
        if self.backend not in ("auto", "dxgi", "wgc") or self._dx_disabled:
            return False
        size = self._primary_size()
        if not size:
            return False
        pw, ph = size
        return not (x < 0 or y < 0 or x + w > pw or y + h > ph)   # DXGI yolu yalnızca ana ekran için

    HOLD_TRIES = 5          # kare tutulurken: bırakıp yenisini istedikten sonra en çok bu kadar deneme
    HOLD_WAIT_S = 0.006     # denemeler arasında (toplam ~25 ms: 60 FPS'lik bir oyunda bir sonraki kare gelir)

    def _hold_frame(self) -> bool:
        """DXGI karesini bir sonraki bakışa kadar elde tutar (Microsoft'un önerdiği kullanım).

        Windows, masaüstü çoğaltmada kare programın elinde DEĞİLKEN ekrana gelen her kareyi çoğaltma yüzeyine
        kopyalar (IDXGIOutputDuplication::ReleaseFrame belgesi: "boşa giden ekran kartı işi"; önerilen, kareyi bir
        sonrakini istemeden hemen önce bırakmaktır). dxcam ise kareyi alır almaz bırakır: program saniyede 2-10 kez
        bakarken Windows oyunun saniyedeki 60-110 karesinin hepsini 4K olarak kopyalar. dxcam'da bunun ayarı yok; iç
        alanlarıyla kurulur: kareyi erken bırakma kapatılır, yakalamanın sonundaki bırakma da atlanır; dxcam bir sonraki
        yakalamanın başında, yenisini istemeden hemen önce kendisi bırakır. Kurulamazsa (dxcam'ın başka sürümü) False
        döner ve yakalama eskisi gibi çalışır. screen.dxgi_hold ayarı varsayılan olarak kapalıdır; etkisini FPS deneyi
        ölçer (deney.py)."""
        dx = self._dx
        dup = getattr(dx, "_duplicator", None)
        if dup is None or not hasattr(dup, "early_release_frame") or not hasattr(dup, "_frame_held") \
                or not callable(getattr(dx, "_release_frame_if_late_release", None)):
            return False
        try:
            dup.early_release_frame = False
            dx._release_frame_if_late_release = lambda: None     # (nesneye özel: sınıfa dokunulmaz)
        except (AttributeError, TypeError):                      # (alanları yazılamayan bir sürüm)
            return False
        return True

    def _dxgi_frame(self, x: int, y: int, w: int, h: int, tries: int):
        if self._dx is None:
            dxcam = _import_dxcam()
            self._dx = dxcam.create(output_color="BGRA")
            if self._dx is None:
                raise RuntimeError("dxcam başlatılamadı")
            self.hold_active = self._hold_frame() if self.hold else False
            if self.hold:
                log.info("DXGI kare tutma: %s", "açık" if self.hold_active else "kurulamadı (dxcam'ın bu sürümünde yok)")
        wait = 0.02
        if self.hold_active:
            # (Ekran değişince dxcam çoğaltıcıyı yeniler; yenisi kareyi yine erken bırakır: ayar yeniden konur.)
            dup = getattr(self._dx, "_duplicator", None)
            if getattr(dup, "early_release_frame", False):
                dup.early_release_frame = False
            # Tutulan kare bırakılınca yenisi ancak ekrana bir sonraki kare gelince hazır olur: kısa aralıklarla dene
            tries, wait = max(tries, self.HOLD_TRIES), self.HOLD_WAIT_S
        frame = None
        for attempt in range(max(1, tries)):  # ekran o an değişmiyorsa yeni kare gelmeyebilir; kısa süre bekle
            frame = self._dx.grab(region=(int(x), int(y), int(x + w), int(y + h)))
            if self.frames_supported is not False:
                try:
                    self._count_frames()
                except Exception:
                    self.frames_supported = False
            if frame is not None:
                break
            if attempt + 1 < tries:
                time.sleep(wait if attempt < self.HOLD_TRIES else 0.02)
        if frame is None:
            return None
        arr = np.array(frame, dtype=np.uint8, copy=True)   # kare sonra da kullanılacak: kendi kopyamız
        if arr.ndim != 3 or arr.shape[2] != 4:
            return None
        return arr

    def _grab_gdi_array(self, x: int, y: int, w: int, h: int) -> np.ndarray:
        import mss
        sct = getattr(self._local, "sct", None)
        if sct is None:
            sct = mss.mss()
            self._local.sct = sct
        shot = sct.grab({"left": int(x), "top": int(y), "width": int(w), "height": int(h)})
        return np.frombuffer(bytes(shot.bgra), dtype=np.uint8).reshape(int(shot.height), int(shot.width), 4)

    OWN_EVERY_S = 0.25           # kendi pencerelerimizin yeri en çok bu sıklıkta sorulur
    OWN_FILL = 24                # ... kapladıkları yer bu koyu griyle doldurulur (hep aynı: "değişti" de denmez)
    OWN_TELL_EVERY_S = 5.0       # kapatmanın başladığı / bittiği günlüğe en çok bu sıklıkta yazılır

    def grab_array(self, x: int, y: int, w: int, h: int, fresh_only: bool = False):
        """Görüntü, (yükseklik, genişlik, 4) BGRA dizisi olarak. fresh_only: DXGI'da son okumadan beri yeni kare
        yoksa None döner (ekran değişmemiş demektir; canlı çeviri boşuna okuma yapmasın).

        Programın kendi pencerelerinin (yan pencere, Ayarlar, sözlük, rehber) kapladığı yer düz bir
        renkle doldurulur: program kendi yazısını okuyup çevirmesin (bkz. winutil.own_window_rects)."""
        arr = self._grab_array(x, y, w, h, fresh_only)
        return arr if arr is None else self._mask_ignored(self._mask_own(arr, int(x), int(y)), int(x), int(y))

    def _mask_ignored(self, arr, x: int, y: int):
        """Görüntünün (sol üst köşesi ekranda x, y), kullanıcının "burayı okuma" dediği yerlerini doldurur."""
        rects = [(left, top, left + w, top + h) for left, top, w, h in self.ignored()]
        return self._fill(arr, x, y, rects)[0] if rects else arr

    def _own_now(self) -> list:
        now = time.monotonic()
        if now - self._own_t >= self.OWN_EVERY_S:
            self._own_t = now
            try:
                self._own = [tuple(int(v) for v in r) for r in (self.own_rects() or [])]
            except Exception:  # noqa: BLE001 — öğrenilemezse hiçbir yer kapatılmaz
                self._own = []
        return self._own

    def _mask_own(self, arr, x: int, y: int):
        """Görüntünün (sol üst köşesi ekranda x, y), kendi pencerelerimizin altında kalan kısmını doldurur."""
        rects = self._own_now()
        if not rects:
            self._own_tell(0.0)
            return arr
        arr, area, count = self._fill(arr, x, y, rects)
        self.own_masked += count
        self._own_tell(area / float(max(1, arr.shape[0] * arr.shape[1])))
        return arr

    def _fill(self, arr, x: int, y: int, rects):
        """rects ([(sol, üst, sağ, alt)], ekran pikseli) düz renkle doldurulur: (görüntü, dolan piksel, dolan yer)."""
        h, w = int(arr.shape[0]), int(arr.shape[1])
        owned, area, count = False, 0, 0
        for left, top, right, bottom in rects:
            x0, y0, x1, y1 = max(0, left - x), max(0, top - y), min(w, right - x), min(h, bottom - y)
            if x1 <= x0 or y1 <= y0:
                continue
            if not owned:
                if not arr.flags.writeable or arr.base is not None:
                    arr = arr.copy()        # (yakalama arabelleğinin kendisine yazılmaz)
                owned = True
            arr[y0:y1, x0:x1, :3] = self.OWN_FILL
            count += 1
            area += (x1 - x0) * (y1 - y0)
        return arr, area, count

    def _own_tell(self, share: float) -> None:
        """Okunan yerin bir kısmı kendi penceremiz yüzünden kapatılmaya başlayınca ve bu bitince günlüğe
        bir satır yazar. Örnek: oyunun arkasındaki Ayarlar penceresi yüzünden ekranın beşte biri okunmuyordu;
        günlükte bunu söyleyen hiçbir şey yoktu, tanı kaydının görüntülerinden bulundu."""
        on = share > 0.0
        if on == self._own_on:
            return
        now = time.monotonic()
        if now - self._own_told < self.OWN_TELL_EVERY_S:
            return                          # (sık değişiyorsa günlük dolmasın; durum bir sonraki bakışta yine sınanır)
        self._own_on, self._own_told = on, now
        if on:
            log.info("Kendi penceremiz okunan yerin önünde duruyor: kapladığı yer okunmuyor (okunan yerin %%%d'i)",
                     max(1, round(share * 100)))
        else:
            log.info("Kendi penceremiz artık okunan yerin önünde değil: her yer okunuyor")

    def _grab_array(self, x: int, y: int, w: int, h: int, fresh_only: bool = False):
        if self._wgc is not None:
            answered, arr = self._wgc_frame(x, y, w, h, fresh_only)
            if answered and (arr is not None or fresh_only):
                return arr
        if self._dxgi_possible(x, y, w, h):
            try:
                arr = self._dxgi_frame(x, y, w, h, tries=1 if fresh_only else 12)
                if arr is not None:
                    self._dx_errors = 0
                    self.last_backend = "DXGI"
                    if self._wgc is not None and self._wgc_first:
                        self._dx_bright = int(arr[::32, ::32, :3].max()) > 16   # (devir denetimi için)
                    return arr
                if fresh_only:
                    return None
            except Exception as exc:
                self._release_dx()
                if self.hold:
                    # Kare tutma denenmemiş bir yol: hata onunla ilgili olabilir. DXGI'dan vazgeçmeden önce tutmayı
                    # kapat ve bir sonraki bakışta eski yöntemle yeniden dene (bu bakış GDI ile alınır).
                    self.hold = False
                    log.warning("DXGI yakalama kare tutarken başarısız (%s): kare tutma kapatıldı", exc)
                else:
                    self._dx_errors += 1
                    log.warning("DXGI yakalama başarısız (%s), GDI kullanılacak", exc)
                    if self._dx_errors >= 3:
                        self._dx_disabled = True
        arr = self._grab_gdi_array(x, y, w, h)
        self.last_backend = "GDI"
        return arr

    def grab(self, x: int, y: int, w: int, h: int) -> tuple[bytes, int, int]:
        arr = self.grab_array(x, y, w, h)
        return np.ascontiguousarray(arr).tobytes(), int(arr.shape[1]), int(arr.shape[0])


class WinOcr:
    """Windows'un yerleşik OCR motoru (Windows.Media.Ocr). Aynı iş parçacığından kullanılmalı."""

    def __init__(self):
        self.engine = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.lang_tag: str | None = None
        self.installed: list[str] = []
        self.error: str | None = None
        self.warning: str | None = None
        self.max_dim = 4000
        self.last_tilt: dict | None = None      # son okumada okuyucunun bildirdiği eğiklik (bkz. lines_from)
        self._tilt_sign = 0                     # ... açının öğrenilen yönü (0: henüz ölçülemedi)
        self._tilt_told = False                 # ... günlüğe bir kez yazıldı

    @staticmethod
    def match_language(want: str, installed: list[str]) -> str | None:
        want_l = (want or "").lower()
        for tag in installed:
            if tag.lower() == want_l:
                return tag
        base = want_l.split("-")[0]
        for tag in installed:
            if tag.lower().split("-")[0] == base:
                return tag
        return None

    def init(self, want_tag: str) -> bool:
        self.error = None
        self.warning = None
        try:
            import ctypes
            try:
                ctypes.windll.ole32.CoInitializeEx(None, 0)  # MTA
            except Exception:
                pass
            from winrt.windows.globalization import Language
            from winrt.windows.media.ocr import OcrEngine
        except Exception as exc:
            self.error = f"Windows OCR kullanılamıyor: {exc}"
            return False
        if self.loop is None:
            self.loop = asyncio.new_event_loop()
        try:
            self.installed = [str(lang.language_tag) for lang in OcrEngine.available_recognizer_languages]
        except Exception as exc:
            log.warning("OCR dilleri okunamadı: %s", exc)
            self.installed = []
        try:
            self.max_dim = int(OcrEngine.max_image_dimension) or 4000
        except Exception:
            self.max_dim = 4000
        engine = None
        tag = self.match_language(want_tag, self.installed)
        if tag:
            try:
                engine = OcrEngine.try_create_from_language(Language(tag))
            except Exception as exc:
                log.warning("OCR motoru oluşturulamadı (%s): %s", tag, exc)
        if engine is None:
            engine = OcrEngine.try_create_from_user_profile_languages()
            self.warning = (f"{want_tag} OCR dil paketi yüklü değil — 'kur.bat' dosyasını yeniden "
                            "çalıştırın. Şimdilik Windows'un kendi dili kullanılıyor.")
            tag = "Windows dili"
        if engine is None:
            self.error = "Hiç OCR dili bulunamadı — 'kur.bat' dosyasını yeniden çalıştırın."
            return False
        self.engine = engine
        self.lang_tag = tag
        return True

    def recognize(self, bgra: bytes, w: int, h: int) -> list[OcrLine]:
        if self.engine is None or self.loop is None:
            raise RuntimeError(self.error or "OCR hazır değil")
        return self.loop.run_until_complete(self._recognize(bgra, w, h))

    async def _recognize(self, bgra: bytes, w: int, h: int) -> list[OcrLine]:
        from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
        from winrt.windows.storage.streams import DataWriter
        writer = DataWriter()
        written = False
        for convert in (bytes, bytearray, list):
            try:
                writer.write_bytes(convert(bgra))
                written = True
                break
            except Exception as exc:  # pywinrt sürümüne göre kabul edilen tür değişiyor
                log.debug("write_bytes(%s) olmadı: %s", convert.__name__, exc)
                writer = DataWriter()
        if not written:
            raise RuntimeError("Görüntü OCR motoruna aktarılamadı")
        buffer = writer.detach_buffer()
        bitmap = SoftwareBitmap.create_copy_from_buffer(buffer, BitmapPixelFormat.BGRA8, w, h,
                                                        BitmapAlphaMode.PREMULTIPLIED)
        result = await self.engine.recognize_async(bitmap)
        return self.lines_from(result, w, h)

    def lines_from(self, result, w: int, h: int) -> list[OcrLine]:
        """Okuyucunun sonucunu satırlara çevirir.

        Okuyucu görüntüyü eğik bulduysa (result.text_angle) sözcük kutuları onun DÖNDÜRDÜĞÜ görüntünün
        koordinatlarındadır: asıl görüntününkine geri çevrilir (bkz. egiklik.py). Ne yapıldığı self.last_tilt'te
        kalır (None: açı yok); çağıran, okuyucunun yanıldığı okumayı bir de beyaz yazı okumasıyla doğrular."""
        raw = []
        for line in result.lines:
            words = []
            for word in line.words:
                rect = word.bounding_rect
                words.append((str(word.text), rect.x, rect.y, rect.width, rect.height))
            raw.append((str(line.text), words))
        self.last_tilt = None
        try:
            angle = result.text_angle
        except Exception:
            angle = None
        if angle is not None:
            raw, info = egiklik.untilt(raw, angle, w, h, self._tilt_sign)
            if info:
                if info["ogrenildi"]:
                    self._tilt_sign = info["isaret"]
                if info["yanlis"] and not self._tilt_told:
                    self._tilt_told = True
                    log.info("Windows okuyucusu görüntüyü eğik sandı (açı %.1f°): kutular geri döndürüldü, okuma beyaz "
                             "yazı okumasıyla doğrulanacak (bundan sonrakiler yalnızca sayılır)", info["aci"])
                self.last_tilt = info
        lines: list[OcrLine] = []
        for text, words in raw:
            if not words:
                lines.append(OcrLine(text, 0.0, 0.0, 0.0, 0.0))
                continue
            parts = split_line_words(words)
            if len(parts) == 1:   # bölünmediyse OCR'ın kendi satır metni (boşluksuz yazan dillerde de doğru)
                parts[0].text = text
            lines.extend(parts)
        return lines


class ScreenWorker(threading.Thread):
    """Ekran okuma işlerini kendi iş parçacığında yürütür (tek seferlik ya da canlı izleme)."""

    def __init__(self, cfg, translator, on_status, on_ready=None, on_blocks=None):
        super().__init__(name="ekran", daemon=True)
        self.cfg = cfg
        self.translator = translator
        self.on_status = on_status      # on_status(metin, seviye)
        self.on_ready = on_ready        # on_ready(kurulu_diller, kullanılan_dil)
        self.on_blocks = on_blocks      # on_blocks(alan, öbekler, canlı_mı, yeniler) — yerinde çeviri şeritleri
        self.live = False               # canlı çeviri: ekranı sürekli izler, yazıların üstüne şerit çeker
        self._live_wanted = None        # set_live ile hemen değişir (None: self.live'a uy)
        self._rec = None                # "kara kutu" kaydı (yalnızca tanı kaydı açıkken; bkz. kayit.py)
        self._rec_shown: dict = {}      # ... en son bildirilen şeritler
        self._live_why = ""             # ... bu bakışta ne yapıldı / neden okunmadı
        self.live_rect = None
        self._live_next = 0.0
        self._live_seen: collections.deque = collections.deque(maxlen=80)
        # Önde başka bir programın penceresi varken canlı çeviri bekler (bkz. onde.py)
        self.front = onde.FrontGuard(winutil.front_window, winutil.process_name, shown=winutil.program_shown,
                                     at=winutil.windows_at)
        self.on_away = None             # on_away(program adı | None): önde başka program var / izlenen yeniden önde
        self._names = None              # oyunun adlarını bulan nesne: bir kez kurulur (bkz. name_finder)
        self._names_lock = threading.Lock()   # (sözlük penceresi de ister: iki ayrı nesne kurulmasın)
        self._names_state = None        # ... sözlüğe en son verilen (oyun, sürüm)
        self._front_screen = None       # izlenen ekranın tamamı (x, y, genişlik, yükseklik); seçili alan değil
        self._away_t = 0.0              # önde başka program görüldüğü an (0: yok)
        self._away_hard = False         # ... şeritler kaldırıldı, ekran yakalama bırakıldı
        self._away_back = 0.0           # ... beklerken izlenen programın yeniden önde görüldüğü an (0: önde değil)
        # Çeviri istekleri hep aynı birkaç iş parçacığından gider: her birinin Google bağlantısı açık kalır (her
        # çeviride yeniden bağlanılmaz). Önceden her okumada yeni iş parçacıkları açılıyor, bağlantı hiç
        # sürmüyordu. Canlı çeviride çeviri beklenirken ekran izlenmeye devam eder (sonuç kuyruktan gelir).
        self._tr_pool: ThreadPoolExecutor | None = None
        self._fix_pool: ThreadPoolExecutor | None = None   # hızlı kip: ardından istenen çevrim içi çeviriler
        self._pool_lock = threading.Lock()
        self._tr_last = -1e9            # en son ne zaman Google'a gidildi (boşta bağlantı sıcak tutulur)
        self._live_gen = 0              # canlı çeviri her açılıp kapanınca artar: eski çeviriler atılır
        self._live_inflight: set = set()   # çevirisi beklenen yazılar (aynısı yeniden istenmesin)
        self._live_reset()
        self.grabber = ScreenGrabber(cfg.get("screen.capture_backend") or "auto",
                                     hold=bool(cfg.get("screen.dxgi_hold")), wgc=bool(cfg.get("screen.wgc", True)),
                                     wgc_full_speed=bool(cfg.get("screen.wgc_full_speed", True)))
        self.grabber.ignored = lambda: ignored_regions(cfg)
        self._own_seen: collections.deque = collections.deque(maxlen=8)   # WGC karesinde kendi şeridi görülen anlar
        self.ocr = WinOcr()
        # Satırları bir daha okuyan model (kalın sayılar, karmaşık zemindeki altyazı); _init_ocr'da yüklenir
        try:
            reader_threads = int(cfg.get("screen.reader_threads", 0) or 0)
        except (TypeError, ValueError):
            reader_threads = 0
        self.reader = satir_oku.LineReader(threads=reader_threads if reader_threads > 0 else satir_oku.auto_threads())
        self._reread_cache: collections.OrderedDict = collections.OrderedDict()
        # Satırların yerini bulan model: Windows OCR'ın parça parça ya da hiç okumadığı satırlar (bkz. satir_bul)
        self.finder = satir_bul.LineFinder(threads=self.reader.threads)
        self._find_cache: collections.OrderedDict = collections.OrderedDict()
        self._finder_errors = 0
        self._q: queue.Queue = queue.Queue()
        self._stop_event = threading.Event()
        self.last_capture_black = False

    # --- dışarıdan çağrılır --------------------------------------------------------
    def request_inplace(self, rect) -> None:
        """Alandaki yazıları bir kez okur; her yazının üstüne çevirisi için şerit çekilir."""
        self._q.put(("inplace", tuple(int(v) for v in rect)))

    def set_live(self, enabled: bool, rect=None, screen=None) -> None:
        """Canlı çeviri: alanı (genelde tüm oyun ekranı) sürekli izler; yazı değişince şeritler yenilenir.
        screen: izlenen ekranın tamamı (x, y, genişlik, yükseklik): önde başka bir programın penceresi var mı diye
        bakılırken kullanılır (verilmezse alanın kendisi)."""
        self._live_wanted = bool(enabled)   # hemen: o an süren okuma bitince sonucunu göndermesin
        self._q.put(("live", bool(enabled), tuple(int(v) for v in rect) if rect else None,
                     tuple(int(v) for v in screen) if screen else None))

    def _live_emit(self, rect, blocks, fresh) -> None:
        if self._live_wanted is False:
            return
        self._note_gone(blocks)
        if self._rec is not None:
            self._rec_strips(blocks)
        self.on_blocks(rect, list(blocks), True, list(fresh))

    # --- "kara kutu" kaydı (tanı kaydı açıkken; bkz. kayit.py) ----------------------------------
    def _rec_sync(self):
        """Tanı kaydı ayarına göre kaydı açar/kapatır; açık kaydı (yoksa None) verir."""
        want = bool(self.cfg.get("screen.debug_dump"))
        rec = self._rec
        if rec is not None and (not want or not rec.ok):
            rec.close()
            rec = self._rec = None
            if want:
                self._rec_failed = True   # yazılamadı: ayar kapatılıp açılana kadar yeniden denenmez
                return None
        if want and rec is None and not getattr(self, "_rec_failed", False):
            try:
                from . import __version__
                from .config import APP_DIR
                keys = ("screen.live_interval_s", "screen.live_fast_interval_s", "screen.live_wait_interval_s",
                        "screen.settle_max_s", "screen.ocr_max_pixels", "screen.hold_strips")
                head = {"surum": __version__, "alan": [int(v) for v in (self.live_rect or ())],
                        "kare_px": self.LIVE_TILE, "adim": self.LIVE_STEP,
                        "ayar": {k: self.cfg.get(k) for k in keys},
                        # kare haritalarındaki bitler (en düşük bitten başlayarak)
                        "bitler": {"degisim": ["degisti", "yazi_degisti", "belirdi", "aydinlandi", "yeni_durdu",
                                               "kayma", "duran_yazi_sustu"],
                                   "durum": ["bekliyor", "bekleyen_yazi", "bekleyen_yeni", "hep_kipirdayan",
                                             "farkli", "az_farkli", "kipirdiyor", "sicak"]},
                        "yakalama": str(self.grabber.last_backend or "")}
                rec = self._rec = kayit.TickRecorder(APP_DIR / "tani", head)
                self._rec_shown = {}
            except Exception:
                self._rec_failed = True
                log.debug("Kara kutu kaydı açılamadı", exc_info=True)
        elif not want:
            self._rec_failed = False
        return rec

    def _rec_note(self, kind: str, build) -> None:
        """Kara kutuya bir olay yazar (kayıt açıksa); ayrıntıları build() verir. Buradaki hiçbir hata canlı çeviriye
        yansımaz: tanı aracı çeviriyi bozmasın."""
        rec = self._rec
        if rec is None:
            return
        try:
            rec.note(kind, **build())
        except Exception:
            log.debug("Kara kutu: olay yazılamadı", exc_info=True)

    def _rec_strips(self, blocks) -> None:
        """Konan ve kalkan şeritleri kayda yazar (bir öncekine göre fark)."""
        rec = self._rec
        try:
            now = {}
            for b in blocks:
                key = (str(b.get("text", "")), tuple(int(v) for v in b.get("rect", ())))
                now[key] = str(b.get("translation", ""))
            old = self._rec_shown
            for key in now.keys() - old.keys():
                rec.note("serit+", y=kayit.clip(key[0]), c=kayit.clip(now[key]), k=list(key[1]))
            for key in old.keys() - now.keys():
                rec.note("serit-", y=kayit.clip(key[0]), k=list(key[1]))
            self._rec_shown = now
        except Exception:
            log.debug("Kara kutu: şeritler yazılamadı", exc_info=True)

    def _rec_state(self, rec, started: float, interval: float) -> None:
        """Bakışın sonunda okuyucunun durumu: kare haritaları ve bekleme kapıları."""
        try:
            p = self._live_pending
            rec.scalar(karar=self._live_why or "iş yok", ara=round(interval, 3), serit=len(self._live_blocks),
                       yak=int(self._grab_last * 1000), bekleyen_ceviri=len(self._live_inflight),
                       kapi=[round(max(0.0, g - started), 3) for g in (
                           self._live_ocr_next, self._live_text_next, self._live_hot_next, self._live_full_next)])
            if p is None:
                return
            flags = np.zeros(p.shape, np.uint8)
            maps = (p, self._live_pending_text, self._live_pending_new, self._live_perp, self._live_differs,
                    self._live_differs_low, self._live_busy)
            for bit, m in enumerate(maps):
                if m is not None and m.shape == p.shape:
                    flags |= (m.astype(np.uint8) << np.uint8(bit))
            heat = self._live_heat
            if heat is not None and heat.shape == p.shape:
                flags |= ((heat > 0.45).astype(np.uint8) << np.uint8(7))
            out = {"durum": flags}
            q = self._live_quiet_until
            if q is not None and q.shape == p.shape:
                out["sus"] = kayit.quantize(np.maximum(q - started, 0.0), 10.0)
            counts = self._live_empty
            if counts is not None and counts.shape == p.shape:
                out["bos"] = counts.astype(np.uint8)
            if rec.fresh_file:
                # Dosyanın ilk bakışı: geçmişe bağlı haritalar bir kez yazılır (sonrası "degisim"/"durum" bitlerinden
                # yeniden hesaplanabilir; her bakışta yazılsalar kaydın üçte birini tutuyorlardı).
                for name, m in (("a_isi", self._live_heat), ("a_isi_y", self._live_heat_slow),
                                ("a_bisi", self._live_white_heat), ("a_bisi_y", self._live_white_slow),
                                ("a_kisi", self._live_busy_slow)):
                    if m is not None and m.shape == p.shape:
                        out[name] = kayit.quantize(m, 255.0)
                still, since = self._live_still, self._live_busy_since
                if still is not None and still.shape == p.shape:
                    out["a_dur"] = still.astype(np.uint8)
                if since is not None and since.shape == p.shape:
                    out["a_kipir"] = kayit.quantize(np.where(since > 0.0, started - since, 0.0), 10.0)
            rec.arrays(**out)
        except Exception:
            log.debug("Kara kutu: durum yazılamadı", exc_info=True)

    def set_language(self, tag: str) -> None:
        self._q.put(("lang", tag))

    def set_capture_hold(self, enabled: bool) -> None:
        """DXGI karesini bakışlar arasında elde tutma (⚙ > "Ekran yakalamada kareyi elde tut"): yakalama oturumu
        yeni ayarla yeniden açılır (ekran iş parçacığında)."""
        self._q.put(("hold", bool(enabled)))

    def set_capture_wgc(self, enabled: bool) -> None:
        """Canlı çeviride yeni yakalama yöntemi (WGC; ⚙ > "FPS sayacı düşmesin…"): ekran iş parçacığında uygulanır.
        Kapatılınca yardımcı süreç kapanır ve yakalama eski yöntemle (DXGI) sürer."""
        self._q.put(("wgc", bool(enabled)))

    def stop(self) -> None:
        self._stop_event.set()
        self._q.put(("stop",))
        if self._names is not None:
            self._names.flush(force=True)          # bekleyen aday sayıları da dosyaya yazılsın
        for pool in (self._tr_pool, self._fix_pool):
            if pool is not None:
                pool.shutdown(wait=False, cancel_futures=True)

    def _pool(self) -> ThreadPoolExecutor:
        if self._tr_pool is None:
            self._tr_pool = ThreadPoolExecutor(max_workers=self.TR_THREADS, thread_name_prefix="serit-ceviri")
        return self._tr_pool

    def _refine_pool(self) -> ThreadPoolExecutor:
        """Hızlı kipte modelin çevirisinin ardından istenen çevrim içi çeviriler ayrı iş parçacıklarında bekler:
        Google yavaşken (0,5-1,4 sn) sıradaki yazının hızlı çevirisi onların arkasında kalmasın."""
        with self._pool_lock:              # (çeviri iş parçacıklarından çağrılır: aynı anda iki kez kurulmasın)
            if self._fix_pool is None:
                self._fix_pool = ThreadPoolExecutor(max_workers=self.TR_THREADS, thread_name_prefix="serit-duzeltme")
            return self._fix_pool

    # --- iş parçacığı ---------------------------------------------------------------
    def run(self) -> None:
        # Ekran okuma oyundan sonra gelsin: bu iş parçacığı düşük öncelikte (süreç de "normalin altında")
        winutil.set_thread_priority(winutil.THREAD_PRIORITY_BELOW_NORMAL)
        self._init_ocr(self.cfg.get("ocr_language") or "en-US")
        while not self._stop_event.is_set():
            now = time.monotonic()
            timeout = 0.5
            if self.live and self.live_rect:
                timeout = min(timeout, max(0.02, self._live_next - now))
            try:
                cmd = self._q.get(timeout=timeout)
            except queue.Empty:
                cmd = None
            try:
                if cmd is None:
                    now = time.monotonic()
                    if self.live and self.live_rect and now >= self._live_next:
                        if self._live_away(now):
                            self._live_next = now + self.AWAY_CHECK_S
                            if self._away_back:           # dönüş beklemesi: süresi dolar dolmaz okunur
                                self._live_next = min(self._live_next, self._away_back + self.AWAY_BACK_S)
                        else:
                            self._live_tick()
                elif cmd[0] == "stop":
                    break
                elif cmd[0] == "inplace":
                    self._inplace_once(cmd[1])
                    self._release_if_idle()
                elif cmd[0] == "live":
                    self.live = cmd[1]
                    if cmd[2]:
                        self.live_rect = cmd[2]
                    if len(cmd) > 3 and cmd[3]:
                        self._front_screen = cmd[3]
                    self._live_next = 0.0
                    self._live_reset()
                    self._away_clear()
                    if cmd[1]:
                        self.front.reset()        # izlenen program baştan belirlenir (şu an önde olan)
                        note = getattr(self.translator, "note_live", None)
                        if callable(note):
                            note()                # ilk altyazı el sıkışmayı beklemesin (bkz. Translator.keep_warm)
                    if self._rec is not None:     # (kara kutu: açılıp kapanma da kayda girsin, son bakış yazılsın)
                        self._rec_note("canli", lambda: {"acik": bool(cmd[1]),
                                                         "alan": [int(v) for v in (self.live_rect or ())]})
                        self._rec.flush()
                        self._rec_shown = {}
                    self._live_seen.clear()
                    self._tr_last = -1e9         # açılınca bağlantılar hemen ısıtılsın (saat açılıştan beri sayar)
                    self._own_seen.clear()
                    self.grabber.live_mode(bool(cmd[1]))   # (WGC yardımcı süreci canlı çeviriyle açılır/kapanır)
                    self._release_if_idle()
                elif cmd[0] == "live_tr":
                    self._live_translated(cmd[1], cmd[2])
                elif cmd[0] == "live_fix":
                    self._live_refined(cmd[1], cmd[2])
                elif cmd[0] == "lang":
                    self._init_ocr(cmd[1])
                elif cmd[0] == "wgc":
                    self.grabber.set_wgc(bool(cmd[1]))
                    self._grab_ema = 0.0
                    log.info("Ekran yakalama: yeni yöntem (WGC) %s", "açıldı" if cmd[1] else "kapatıldı")
                elif cmd[0] == "hold":
                    # Yakalama oturumu kapatılır; bir sonraki bakış yeni ayarla açar (kısa bir duraksama olur)
                    self.grabber.hold = bool(cmd[1])
                    self.grabber.release()
                    self._grab_ema = 0.0
                    log.info("Ekran yakalama: kare elde tutma %s", "açıldı" if cmd[1] else "kapatıldı")
            except Exception as exc:
                log.exception("Ekran işi hatası")
                self.on_status(f"Ekran okunamadı: {exc}", "error")
        if self._rec is not None:
            self._rec.close()
            self._rec = None
        try:
            self.grabber.close()                  # (WGC yardımcı süreci program kapanırken açık kalmasın)
        except Exception:
            log.debug("Yakalayıcı kapatılamadı", exc_info=True)

    # --- yerinde çeviri (şeritler) ------------------------------------------------------
    def _release_if_idle(self) -> None:
        if not self.live:
            self.grabber.release()

    def _ocr_blocks(self, rect, bgra: bytes, gw: int, gh: int, allow_upscale: bool = True,
                    dual=None, expect_text: bool = False, expect=None, trace: list | None = None,
                    calm: bool = False) -> list[Block]:
        """Görüntüdeki yazı öbekleri, ekran (fiziksel piksel) koordinatlarıyla. expect: görüntüde yeni beyaz yazının
        belirdiği yerler [(x0, y0, x1, y1)]; ilk okuma oralarda bir şey bulamazsa beyaz yazı okuması da yapılır.
        calm: görüntü durgun bir arayüz parçası (kıpırdayan sahne yok): ikinci okuma yalnızca expect için yapılır."""
        # Büyük görüntü (tüm ekran) en çok ~1920x1080 piksele küçültülerek okunur: işlemci yükü azalır, yazı yine
        # okunur. Ekranın bir şeridi (canlı çeviride değişen yer) ise küçültülmeden, daha net okunur.
        budget = float(self.cfg.get("screen.ocr_max_pixels") or 1920 * 1080)
        scale = min(1.0, (budget / float(max(1, gw * gh))) ** 0.5, self.ocr.max_dim / float(max(gw, gh)))
        self._ocr_rect = (rect[0], rect[1], gw, gh)   # şu an okunan görüntünün ekrandaki yeri (tanı ve testler için)
        img, iw, ih = bgra, gw, gh
        if scale < 0.999:
            img, iw, ih = downscale_bgra(bgra, gw, gh, max(1, int(max(gw, gh) * scale)))
        elif allow_upscale and self.cfg.get("screen.upscale_small", True) and gh < 500 and gw * gh < 600_000 \
                and max(gw, gh) * 2 <= self.ocr.max_dim:
            img, iw, ih = upscale_bgra(bgra, gw, gh, 2)
        factor = iw / float(gw)
        x0, y0 = rect[0], rect[1]
        first = color_text_bgra(img, iw, ih) if self.cfg.get("screen.color_text", True) else img
        lines = self.ocr.recognize(first, iw, ih)
        self._ocr_raw = len(lines)
        tilt = getattr(self.ocr, "last_tilt", None)       # okuyucu görüntüyü eğik bulduysa (bkz. egiklik.py)
        wrong_tilt = bool(tilt and tilt.get("yanlis"))
        if tilt:
            self._stats["eğik sanılan okuma" if wrong_tilt else "eğik okuma"] += 1
        if trace is not None:
            entry = {"okuma": "ilk", "olcek": round(factor, 4), "satirlar": _lines_json(lines)}
            if tilt:
                entry["egik"] = tilt
            trace.append(entry)
        model = self._reader_on()
        if model:
            # Windows OCR satırların yerini verir; cümle satırları modelle bir daha okunur (kalın sayı, düşen harf)
            lines = self._reread_lines(lines, bgra, gw, gh, factor, trace)
        else:
            lines = self._fill_gaps(lines, bgra, gw, gh, factor, trace)
        found = group_blocks(lines)
        mode = self.cfg.get("screen.dual_pass", "auto") if dual is None else dual
        bands = None                      # ikinci okuma görüntünün yalnızca bu satır aralıklarında (None: tamamı)
        if mode == "auto":
            # İkinci okuma yalnızca gerekince ve yalnızca gereken yerde: ilk okumada bir cümlenin içinde bozuk
            # sözcük varsa ya da yazı belirdiği hâlde orada bir şey okunamadıysa
            mode, bands = self._second_pass(found, expect, expect_text, factor, ih, calm)
            if wrong_tilt:
                # Okuyucu sahneyi eğik sandı: kutular geri döndürüldü ama yazı yanlış döndürülmüş görüntüden okundu
                # ("Ward 13" → "Ward 73"). Görüntünün tamamı bir de beyaz yazı olarak okunur; iyisi seçilir.
                mode, bands = True, None
        if mode:
            # İkinci okuma: yalnızca beyaz/açık gri yazı (karmaşık, renkli zemindeki altyazı için)
            lines = []
            for b0, b1 in (bands or [(0, ih)]):
                part, ph = img, ih
                if b0 > 0 or b1 < ih:
                    part = np.frombuffer(img, dtype=np.uint8).reshape(ih, iw, 4)[b0:b1].tobytes()
                    ph = b1 - b0
                self._stats["ikinci okuma"] += 1
                self._stats["ikinci okuma kpx"] += iw * ph // 1000
                self._ocr_rect = (rect[0], rect[1] + b0 / factor, gw, ph / factor)
                for ln in self.ocr.recognize(whiteness_bgra(part, iw, ph), iw, ph):
                    if (b0 > 0 and ln.y < 2) or (b1 < ih and ln.y + ln.h > ph - 2):
                        continue          # aralığın kenarında kesilmiş satır
                    lines.append(OcrLine(ln.text, ln.x, ln.y + b0, ln.w, ln.h, ln.core) if b0 else ln)
            self._ocr_rect = (rect[0], rect[1], gw, gh)
            if trace is not None:
                trace.append({"okuma": "beyaz", "olcek": round(factor, 4), "satirlar": _lines_json(lines),
                              "araliklar": [list(b) for b in bands] if bands else None})
            if model:
                lines = self._reread_lines(lines, bgra, gw, gh, factor, trace)
            alt = group_blocks(lines)
            if bands:
                # Aralığın kenarına dayanan öbek, dışarıda süren bir paragrafın parçası olabilir: alınmaz
                alt = [a for a in alt if not any(
                    (b0 > 0 and a.y - b0 < 1.2 * max(8.0, a.line_h))
                    or (b1 < ih and b1 - (a.y + a.h) < 1.2 * max(8.0, a.line_h))
                    for b0, b1 in bands if b0 <= a.y + a.h / 2 < b1)]
            found = pick_better_blocks(found, alt, self._word_merge())
            found = self._drop_pass_echoes(found, alt)
        blocks = []
        tidy = self._word_merge() is not None
        for b in found:
            text = satir_oku.drop_echo_tail(b.text) if model else b.text    # sona yapışmış yankı atılır
            if text != b.text:
                self._stats["atılan yankı"] += 1
            if tidy:
                fixed = sozcukler.tidy(text)                                # yersiz nokta, çift im, baştaki çizgi
                self._stats["düzeltilen noktalama"] += fixed != text
                text = fixed
                if any(ch.isupper() for ch in text[1:2]):                   # büyük harfli menü yazısı ("START CAME")
                    gloss = self._game_terms(self.cfg.get("incoming_target") or "tr")
                    fixed = sozcukler.fix_caps_label(text, gloss.words() if gloss is not None else None)
                    self._stats["düzeltilen menü yazısı"] += fixed != text
                    text = fixed
            if plausible_text(text):
                blocks.append(Block(text, x0 + b.x / factor, y0 + b.y / factor, b.w / factor, b.h / factor,
                                    b.line_h / factor, b.shaky))
        return blocks

    def _known(self):
        """Sözcük listesi kullanılacaksa sozcukler.known, kullanılmayacaksa None (bkz. _word_merge)."""
        return sozcukler.known if self._word_merge() is not None else None

    PASS_ECHO = 0.6         # ilk okumanın kırıntısı, ikinci okumadaki yazının bir parçasına en az bu kadar benziyorsa atılır

    def _drop_pass_echoes(self, found: list[Block], alt: list[Block]) -> list[Block]:
        """İki okumanın birleşiminden, ikinci (beyaz yazı) okumada düzgün okunmuş bir satırın ilk okumadaki
        bozuk kırıntısını atar.

        Örnek: "[chuckle] Not a human one, that's for sure." altyazısının sonunu ilk okuma "at's
        foystlre." diye, 18 piksel aşağıda ve 101 piksel boyunda bir kutuyla verdi; beyaz yazı okuması satırı doğru
        okudu. Kutular az örtüştüğü için ikisi de kaldı: doğru şeridin yanında 2,2 sn "Ayakta." şeridi durdu.
        Atılan öbek: ikinci okumadan gelmeyen, kırıntı parçası olan, yatayda neredeyse tamamı ikinci okumanın
        kırıntısız bir öbeğinin içinde kalan, dikeyde ona değen ve harfleri onun bir parçasına benzeyen öbek."""
        known = self._known()
        if known is None or not alt or len(found) < 2:
            return found
        clean = [a for a in found if any(a is x for x in alt) and _scrap_counts(a.text, known)[0] == 0]
        if not clean:
            return found
        out = []
        for b in found:
            if any(b is x for x in alt) or _scrap_counts(b.text, known)[0] == 0:
                out.append(b)
                continue
            piece = satir_oku._plain(b.text)
            echo = False
            for a in clean:
                ix = min(b.x + b.w, a.x + a.w) - max(b.x, a.x)
                iy = min(b.y + b.h, a.y + a.h) - max(b.y, a.y)
                if ix < 0.8 * b.w or iy <= 0 or len(piece) < 4:
                    continue
                if _partial_ratio(piece, satir_oku._plain(a.text)) >= self.PASS_ECHO:
                    echo = True
                    break
            if echo:
                self._stats["atılan kırıntı"] += 1
            else:
                out.append(b)
        return out

    def _word_merge(self):
        """Aynı yazının iki okunuşunu sözcük sözcük birleştiren işlev (sozcukler.pick_known) ya da None:
        yalnızca ekran İngilizce okunurken ve sözcük listesi açıkken (screen.word_check)."""
        if not self.cfg.get("screen.word_check", True) or not str(self.ocr.lang_tag or "").lower().startswith("en") \
                or not sozcukler.available():
            return None
        return sozcukler.pick_known

    SECOND_FULL = 0.7       # ikinci okumanın aralıkları görüntünün bu kadarını geçiyorsa tamamı okunur
    DUAL_CALM_RUN = 5       # durgun zeminde en az bu kadar kare boyunca beliren beyaz yazı (altyazı) ikinci okumayı hak eder

    def _second_pass(self, found: list[Block], expect, expect_text: bool, factor: float,
                     ih: int, calm: bool = False) -> tuple[bool, list[tuple[int, int]] | None]:
        """İkinci (beyaz yazı) okuma gerekli mi, gerekliyse görüntünün hangi satır aralıklarında?
        Döner: (gerekli mi, [(y0, y1)] ya da None: görüntünün tamamı).

        Gerektiren üç şey: bozuk okunmuş cümle, yeri güvenilmez öbek, yeni beyaz yazı belirdiği hâlde yanında yazı
        okunamayan yer (expect). Tanı kayıtlarında okumaların yarısından çoğunda görüntünün TAMAMI ikinci kez
        okunuyordu (165 ikinci okumanın yalnızca biri işe yaramıştı: karmaşık zemindeki altyazı); tetikleyen çoğu
        kez eşya kutusundaki resim ya da simgeydi. Artık yalnızca şüpheli yerin satırları okunur."""
        need: list[list[float]] = []
        for b in ([] if calm else found):         # (durgun arayüzde bozuk okunuşu satır okuyucu model düzeltir)
            if b.shaky:
                mid, pad = b.y + b.h / 2, 4.0 * max(8.0, b.h)      # (bkz. pick_better_blocks: komşu parçalar da)
                need.append([mid - pad, mid + pad])
            elif garbled_sentence(b.text):
                pad = 1.5 * max(8.0, b.line_h)
                need.append([b.y - pad, b.y + b.h + pad])
        tile = self.LIVE_TILE * factor
        missing = [box for box in (expect or []) if not _box_has_text(box, found, factor)]
        for _x0, y0, _x1, y1 in missing:
            need.append([y0 * factor - tile, y1 * factor + tile])
        if not need:
            # (yazı bekleniyordu ama yeri belli değil ve hiçbir şey okunamadı: tamamı; durgun arayüzde değil)
            return bool(expect_text and not calm and not any(plausible_text(b.text) for b in found)), None
        for _ in range(6):                    # okunmuş bir öbeği ortasından kesme: aralık öbeğin tamamını kapsasın
            grew = False
            for band in need:
                for b in found:
                    pad = 0.5 * max(8.0, b.line_h)
                    if b.y < band[1] and b.y + b.h > band[0] and (b.y - pad < band[0] or b.y + b.h + pad > band[1]):
                        band[0], band[1], grew = min(band[0], b.y - pad), max(band[1], b.y + b.h + pad), True
            if not grew:
                break
        merged: list[list[int]] = []
        for a, z in sorted((max(0, int(a)), min(ih, int(z) + 1)) for a, z in need):
            if z - a < 8:
                continue
            if merged and a <= merged[-1][1] + 16:
                merged[-1][1] = max(merged[-1][1], z)
            else:
                merged.append([a, z])
        if not merged:
            return False, None
        if len(merged) > 3 or sum(z - a for a, z in merged) > self.SECOND_FULL * ih:
            return True, None
        return True, [(a, z) for a, z in merged]

    REREAD_MAX = 14         # bir okumada modelle yeniden okunacak en çok satır (önbellekten gelenler sayılmaz)
    REREAD_SCAN = 60        # bir okumada en çok bu kadar satıra bakılır (kırpma ve önbellek sorgusu)
    REREAD_CACHE = 600      # son okunan satırların sonucu saklanır (duran yazı her okumada yeniden okunmaz)
    REREAD_MIN_CONF = 0.88

    def _reader_on(self) -> bool:
        """Satır okuyucu model kullanılsın mı? Yalnızca İngilizce ekran yazısında (model Latin harflerini bilir)."""
        if not self.reader.available or not self.cfg.get("screen.line_reader", True):
            return False
        return str(self.ocr.lang_tag or "").lower().startswith("en")

    FIND_CORE = 15.0        # satır bulucuya, yazı boyu bu kadar piksel olacak ölçekte girilir (0,36 ölçekte de buluyor)
    FIND_MAX_PX = 800_000   # bir okumada bulucuya giren toplam piksel (model ölçeğinde); önbellektekiler sayılmaz
    FIND_ROWS = 12          # bir okumada bulucunun satırlarından en çok bu kadarı okunur (önbellektekiler sayılmaz)
    FIND_CACHE = 160        # son aranan pencerelerin sonucu saklanır (duran yazı her okumada yeniden aranmaz)
    FIND_MIN_CONF = 0.90    # bulunan satırın okunuşu en az bu güvenle
    FIND_SURE_CONF = 0.95   # ... yazısı tek başına yeterince belli değilse (ad, noktasız kısa devam, yeni cümle)
    FIND_NEW_CONF = 0.93    # Windows'un hiç görmediği satırın okunuşu en az bu güvenle

    def _finder_on(self) -> bool:
        """Satır bulucu model kullanılsın mı? Bulduğu satırı satır okuyucu okur: o yoksa bu da yok."""
        return self.finder.available and bool(self.cfg.get("screen.line_finder", True)) and self._reader_on()

    def _accept_found(self, kind: str, win: str, rec: str, conf: float, known, want: str = "",
                      below: bool = False) -> bool:
        """Bulucunun bulduğu satırın modelden gelen okunuşu alınsın mı?

        kind "yer": kutusu şişkin okunan satırın asıl yeri aranıyor; okunuş o satırın yazısı (want) olmalı.
        kind "ek": Windows'un hiç görmediği satır (altyazının okunmayan ikinci satırı); gerçek yazı olmalı: güven
        yüksek, sözcükleri bilinen sözcük. kind "satır": Windows'un parça parça ya da bozuk okuduğu satır; okunuş
        Windows'unkine benzemeli, onu içermeli (Windows satırın bir parçasını okumuş) ya da Windows'unki bozuk
        olmalı.

        below: "ek" satır öbeğin ALTINDA (yarım kalan cümlenin devamı). Küçük harfle başlıyorsa cümleyi sürdürdüğü
        yazısından da bellidir: FIND_MIN_CONF güveni yeter. Örnek: altyazının ikinci
        satırı "ails you," he says." aynı karede dar bölgede 0,939, geniş bölgede 0,908 güvenle okundu (eşik
        0,93); geniş bölgenin okunuşu alınmadı, şerit 1 sn yalnızca ilk satırın çevirisiyle durdu (aynı altyazı
        başka bir karede 4,7 sn). Kayıtlardaki gerçek devam satırları 0,908-0,994 arasında."""
        if len(satir_oku._plain(rec)) < 2:
            return False
        if kind == "yer":
            return conf >= self.FIND_MIN_CONF \
                and similarity(normalize_for_compare(rec), normalize_for_compare(want)) >= 0.85
        a, b = satir_oku._plain(win), satir_oku._plain(rec)
        if kind == "ek" or not a:
            first = next((ch for ch in rec if ch.isalnum()), "")        # (baştaki tırnak, ayraç sayılmaz)
            need = self.FIND_MIN_CONF if kind == "ek" and below and first.islower() else self.FIND_NEW_CONF
            if conf < need or not plausible_text(rec):
                return False
            words = _WORD3.findall(rec.lower())
            if known is None:
                return conf >= 0.96 and bool(words)
            good = sum(1 for w in words if known(w))
            if not good and kind == "ek" and below and conf >= self.FIND_SURE_CONF and len(rec.split()) <= 3 \
                    and rec.rstrip()[-1:] in ".!?…":
                # Cümlenin sonuna kalan ad ("You should go and talk to" / "Clementine."): listede yoktur, ama büyük
                # harfle başlayan düzgün bir sözcüktür ve cümleyi bitirir
                junk, solid = _scrap_counts(rec, known)
                return junk == 0 and solid >= 1
            return good >= 1 and len(words) - good <= max(1, len(words) // 4)
        if conf < self.FIND_MIN_CONF:
            return False
        sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
        if sm.ratio() >= 0.5:
            return True
        if len(b) >= len(a) and sum(m.size for m in sm.get_matching_blocks()) >= 0.75 * len(a):
            return True                                    # Windows satırın bir parçasını okumuş
        return conf >= 0.92 and plausible_text(rec) and not (plausible_text(win) and not looks_garbled(win))

    @staticmethod
    def _keeps_place(new_rect, old_rect, line_h: float, shaky: bool) -> tuple[bool, bool]:
        """Aynı yazı yeniden okundu ve yazı ekranda yerinde duruyor: şerit eski yerinde kalsın mı? (kalır mı, yeni
        kutu uzakta mı). Yarım satır boyundan az oynayan kutu OCR'ın titremesidir: kalır. Uzaktaki kutu, yazı
        gerçekten kaymışsa (izi bozulmuşsa) zaten buraya gelmez; yine de kutusu şişkin (yeri güvenilmez) okunuşsa
        kalır, güvenilir okunuşsa şerit oraya gider."""
        far = max(abs(a - b) for a, b in zip(new_rect, old_rect)) > 0.5 * line_h
        return (not far or bool(shaky)), far

    FIND_GAP = 0.3          # bulunan satırın ucu, bu × yazı boyundan dar aralıklarla süren mürekkebe kadar uzar
    FIND_UNION = 2.5        # Windows'un aynı hizadaki satırı en çok bu × yazı boyu taşıyorsa kutuya katılır
    FIND_MERGE = 0.85       # Windows'un okunuşu modelinkine en az bu kadar benziyorsa ikisi birleştirilir
    FIND_GAP_RIGHT = 0.6    # sağ ucun kısaltılmasında izlenen mürekkepte aşılan aralık (sözcük boşluğundan geniş)

    def _fit_found(self, dl: dict, core: float, arr: np.ndarray, gw: int, gh: int,
                   span: tuple[float, float] | None = None) -> None:
        """Bulunan satırın (dl["k"]: çekirdek) yazı kutusunu (dl["t"]) ve okunacak kırpıntısını (dl["r"]) kurar.

        Bulucunun çekirdeği satırın YERİNİ verir, boyunu vermez: çekirdek boyu yazı boyunun 0,5-0,8 katı arasında
        oynar (aynı altyazıda 18-26 piksel), uçları yazının ucundan 0-0,5 çekirdek boyu içeridedir. Satır okuyucu ise
        yazının çevresindeki paya duyarlıdır: dar kırpıntıda boşlukları atar ("IncreasesArmorby3o.Lasts60mand…"),
        geniş kırpıntıda harf düşürür, sağ ucu birkaç piksel oynayınca sondaki noktayı çift ya da hiç okur ("for
        ya.." / "for ya"). O yüzden kutular Windows'un düzgün satırlarındaki ölçülerle kurulur (_reread_lines'ın
        yüzlerce kayıtta denenmiş kırpıntısıyla aynı):
          - dikey: çekirdeğin ortasından 0,62 yazı boyu yukarı, 0,68 aşağı (Windows'un satır kutusu: yazı boyunun
            1,3 katı); okunacak kırpıntı bundan 0,2 yazı boyu daha geniş;
          - yatay: çekirdeğin içinden başlayıp bitişik süren mürekkebin bittiği yer (sondaki nokta, düşen ilk
            harf; sözcük boşluğunu aşmaz); okunacak kırpıntı bundan 0,35 yazı boyu daha geniş.
        core: öbeğin yazı boyu (tam çözünürlükte); çekirdek boyuyla bağdaşmıyorsa ona göre sınırlanır.
        span: Windows'un o hizada okuduğu satırların uçları (x0, x1); kutu en az orayı kapsar.
        dl["edge"] varsa satır oradan başlar (başına yandaki fiyat karışmış: bkz. _find_rows)."""
        k = dl["k"]
        kh = k[3] - k[1]
        core = min(max(float(core), kh / 0.95), kh / 0.45)
        cy = (k[1] + k[3]) / 2.0
        ty0, ty1 = cy - 0.62 * core, cy + 0.68 * core
        edge = dl.get("edge")
        grow = satir_bul.TEXT_GROW * kh
        # Windows'un yazı boyu bozuk okunmuş satırda şişkin gelebiliyor (33 yerine 48-60): kırpıntı gereğinden
        # geniş olur, okuyucu noktalamayı düşürür, şerit de satırdan uzun çıkar. Yazı boyu görüntüden de ölçülür
        # (küçük harf bandı); Windows'unkinden belirgin KÜÇÜK çıkarsa ölçülen alınır (Windows küçültmez, şişirir).
        half = int(1.4 * core) + 1
        my0, my1 = max(0, int(cy) - half), min(gh, int(cy) + half + 1)
        mx0, mx1 = max(0, int(k[0] + grow)), min(gw, int(k[2] - grow))
        if mx1 - mx0 >= 24:
            band = satir_oku.ink_band(arr[my0:my1, mx0:mx1, :3].min(axis=2), int(cy) - my0)
            if band is not None:
                measured = (band[1] - band[0]) / satir_oku.X_BAND
                if max(kh / 0.95, 0.5 * core) <= measured <= 0.87 * core:
                    core = measured
                    ty0 = my0 + band[0] - satir_oku.X_BAND_TOP * core
                    ty1 = ty0 + 1.3 * core
                    self._stats["ölçülen yazı boyu"] += 1
        tx0 = k[0] - grow if edge is None else float(edge)
        tx1 = k[2] + grow
        max_left = 1.2 if edge is None else 0.0
        m = int(0.45 * core) + 1
        ry0, ry1 = max(0, int(ty0)), min(gh, int(ty1) + 1)
        by0, by1 = max(0, ry0 - m), min(gh, ry1 + m)
        # mürekkep, çekirdeğin içinden (yazının üstünde olduğu kesin olan yerden) dışarı doğru izlenir
        s0 = k[0] + grow if edge is None else float(edge)
        s1 = k[2] - grow
        sx0, sx1 = max(0, int(s0 - (max_left + 1) * core)), min(gw, int(s1 + 4 * core))
        if ry1 - ry0 >= 4 and s1 - s0 >= 4 and sx1 - sx0 >= 8:
            low = arr[by0:by1, sx0:sx1, :3].min(axis=2)
            a, b = int(s0) - sx0, int(s1) + 1 - sx0
            inner = (ry0 - by0, ry1 - by0)
            ex0, ex1 = satir_oku.ink_extent(low, a, b, core, max_left=max_left + grow / core,
                                            max_right=2.5 + grow / core, gap=self.FIND_GAP, inner=inner)
            if ex0 < a and edge is None:
                tx0 = min(float(k[0]), float(ex0 + sx0))
            if ex1 > b:
                tx1 = max(float(k[2]), float(ex1 + sx0))
            # Sağ uç: çekirdek, yazının bittiği yeri parlak zeminde 10-20 piksel aşabiliyor ("for ya." → okuyucu
            # "for ya" / "for ya.." okuyor). Çekirdeğin iki boy içerisinden, sözcük boşluğunu aşan aralıkla
            # izlenen mürekkep çekirdeğin ucundan ÖNCE bitiyorsa yazının ucu orasıdır (yalnızca kısaltır: ötesine
            # geçerse silikleşen sonraki sözcüklere uzanır).
            inside = max((k[0] + k[2]) / 2.0, k[2] - 2.0 * kh)
            c = int(inside) + 1 - sx0
            if c - a >= 4:
                _e0, e1 = satir_oku.ink_extent(low, a, c, core, max_left=0.0,
                                               max_right=2.5 + (k[2] - inside) / core, gap=self.FIND_GAP_RIGHT,
                                               inner=inner)
                if e1 > c and k[2] - 1.5 * kh <= e1 + sx0 <= k[2]:
                    tx1 = float(e1 + sx0)
        if span is not None:
            if edge is None:
                tx0 = min(tx0, span[0])
            tx1 = max(tx1, span[1])
        # Görüntünün yan kenarına dayanan satır dışarıda sürüyordur: kutusu kenara kadar uzatılır (çağıran, kenara
        # değen yazıyı "kesilmiş" sayıp bölgeyi büyütür; bkz. _live_read.read_region)
        if k[0] < 1.2 * kh and edge is None:
            tx0 = 0.0
        if gw - k[2] < 1.2 * kh:
            tx1 = float(gw)
        dl["t"] = (tx0, ty0, tx1, ty1)
        dl["r"] = (tx0 - 0.35 * core, ty0 - 0.2 * core, tx1 + 0.35 * core, ty1 + 0.2 * core)

    def _find_rows(self, lines: list[OcrLine], groups: list[list[OcrLine]], arr: np.ndarray, gw: int, gh: int,
                   factor: float, known, by_model: set[int], trace: list | None = None) -> None:
        """Yeri ya da bütünlüğü şüpheli cümle öbeklerinin (bkz. _row_doubt) satırlarını yazı bulucu modelle bulur,
        her satırı bulunan kutudan satır okuyucuyla bir kez okur; groups yerinde değişir.

        Önceden Windows'un verdiği her parça yanındaki yazıya doğru uzatılıp ayrı okunuyor, üst üste binen okunuşlar
        sonradan birleştiriliyordu; parlak zeminde uzatma yanlış yerde duruyor, birleştirme yazıyı ikiliyordu
        (örnek: "…nothing ever seen- othing Ive ever seen—might be just what you're In", "some me place",
        "Hisetew' stew's"), Windows'un hiç görmediği ikinci satır ("feet for days.", "looking for.") da hiç
        okunmuyordu: şerit yalnız ilk satırı örtüyor, çeviri yarım kalıyordu. Şimdi:
          - öbeğin çevresinde bir pencere (yanlara 30 yazı boyu, üste ve alta birer satır) bulucuya verilir;
          - bulunan satır, Windows'un o hizada verdiği parçaların YERİNE geçer. Kutusu ve okunacak kırpıntısı yazı
            boyuna ve mürekkebe göre kurulur (bkz. _fit_found). Okunuşu Windows'unkine benziyorsa onunla
            birleştirilir, benzemiyorsa (Windows bozuk okumuş) olduğu gibi alınır;
          - Windows'un düzgün okuduğu satırla aynı yerdeki bulunan satır ayrıca okunmaz; Windows'un o hizadaki
            satırından kısa kalan (bulucunun parça parça bulduğu) satır kullanılmaz; düzgün satırların yerine geçecek
            okunuş ancak sözcük listesine göre daha iyiyse alınır (bkz. _better_reading). Bu satırlar eskisi gibi
            Windows'un kutusundan okunur;
          - bulunan satırların hemen üstünde/altında, aynı boyda ve hizalı, Windows'un hiç okumadığı satır da eklenir
            (cümle yarım kalmışsa; okunuşu yüksek güvenli ve sözcükleri bilinen sözcükse);
          - kutusu yazısından çok uzun gelen satırın (yeri güvenilmez) asıl yeri, pencerede aynı yazıyı taşıyan
            bulunan satırdır.
        Okunuşu kabul edilmeyen bulunan satır hiçbir şeyi değiştirmez; öbeğin kalan satırları eskisi gibi okunur.
        by_model: modelin okunuşuyla gelen satırların id()'leri (yenileri eklenir)."""
        cand = {gi: doubt for gi, doubt in ((gi, _row_doubt(g, lines)) for gi, g in enumerate(groups)
                                            if _sentence_rows(g)) if doubt is not None}
        # Cümlesi bitmiş tek satırın altında hiç okunmamış ikinci satır (bkz. _next_row_likely): yalnızca o aranır,
        # satırın kendisine dokunulmaz
        ended = {gi for gi, g in enumerate(groups) if gi not in cand and known is not None and _sentence_rows(g)
                 and _next_row_likely(g, arr, float(factor))}
        cand.update((gi, 3) for gi in ended)
        if not cand:
            return
        f = float(factor)

        def box(ln: OcrLine) -> tuple[float, float, float, float]:
            return ln.x / f, ln.y / f, (ln.x + ln.w) / f, (ln.y + ln.h) / f      # tam çözünürlükte

        wins, cores = [], {}

        def group_core(gj: int) -> float:
            """Öbeğin yazı boyu (tam çözünürlükte). Alt ortanca: Windows yazı boyunu şişirir, küçültmez; iki
            parçadan biri şişkinse ("alf ofswhat he's te": 48, yanındaki 33) küçüğü doğrudur."""
            if gj not in cores:
                hs = sorted(max(4.0, _core_height(ln)) for ln in groups[gj] if ln.w > 0 and ln.h > 0)
                cores[gj] = max(6.0, hs[(len(hs) - 1) // 2] / f) if hs else 0.0
            return cores[gj]

        for gi, doubt in cand.items():
            rows = [ln for ln in groups[gi] if ln.w > 0 and ln.h > 0]
            core = group_core(gi)
            x0, y0 = min(ln.x for ln in rows) / f, min(ln.y for ln in rows) / f
            x1, y1 = max(ln.x + ln.w for ln in rows) / f, max(ln.y + ln.h for ln in rows) / f
            tops = sorted(ln.y / f for ln in rows)
            gaps = sorted(b - a for a, b in zip(tops, tops[1:]) if b - a > 0.5 * core)
            my = max(gaps[len(gaps) // 2] if gaps else 0.0, 2.6 * core) + 0.5 * core
            mx = (30.0 if len(rows) <= 2 else 6.0) * core
            wins.append({"box": [max(0, int(x0 - mx)), max(0, int(y0 - my)), min(gw, int(x1 + mx) + 1),
                                 min(gh, int(y1 + my) + 1)], "groups": [gi], "core": core, "doubt": doubt})
        wins = _merge_windows(wins)
        for win in wins:
            # Pencere 32 piksellik ızgaraya oturtulur: Windows'un kutuları okumadan okumaya (ve iki okuma geçişi
            # arasında) birkaç piksel oynar; pencere aynı kalırsa duran yazı önbellekten gelir, yeniden aranmaz.
            x0, y0, x1, y1 = win["box"]
            win["box"] = [x0 // 32 * 32, y0 // 32 * 32, min(gw, -(-x1 // 32) * 32), min(gh, -(-y1 // 32) * 32)]
        wins = sorted(wins, key=lambda w: (w["doubt"], (w["box"][2] - w["box"][0]) * (w["box"][3] - w["box"][1])))
        real: dict[int, bool] = {}

        def is_real(gj: int) -> bool:
            """Öbek gerçek bir yazı mı (çöp kırıntı değil)? Gerçek öbeğin üstündeki bulunan satır onundur."""
            if gj not in real:
                text = join_lines(groups[gj])
                real[gj] = plausible_text(text) and (known is None
                                                     or any(known(w) for w in _WORD3.findall(text.lower())))
            return real[gj]

        budget = {"px": 0, "rows": 0}

        def read(dets: list[dict]) -> None:
            """Bulunan satırları (okunmamışlarını) satır okuyucuyla okur: dl["res"] = (yazı, güven)."""
            fresh = []
            for dl in dets:
                if "res" in dl:
                    continue
                r = dl["r"]
                cx0, cy0 = max(0, int(r[0])), max(0, int(r[1]))
                cx1, cy1 = min(gw, int(r[2]) + 1), min(gh, int(r[3]) + 1)
                if cx1 - cx0 < 8 or cy1 - cy0 < 8:
                    dl["res"] = ("", 0.0)
                    continue
                crop = arr[cy0:cy1, cx0:cx1, :3]
                key = (crop.shape, zlib.crc32(np.ascontiguousarray(crop).tobytes()))
                hit = self._reread_cache.get(key)
                if hit is not None:
                    self._reread_cache.move_to_end(key)
                    self._stats["model önbellek"] += 1
                    dl["res"] = hit
                elif budget["rows"] >= self.FIND_ROWS:
                    dl["res"] = ("", 0.0)                  # bu okumanın bütçesi doldu: sonraki okumada
                else:
                    budget["rows"] += 1
                    fresh.append((dl, crop, key))
            if not fresh:
                return
            t0 = time.perf_counter()
            try:
                results = self.reader.read([c for _dl, c, _k in fresh])
            except Exception:
                log.warning("Satır okuyucu hata verdi; bulunan satırlar okunmadı", exc_info=True)
                results = [("", 0.0)] * len(fresh)
            self._stats["model ms"] += int((time.perf_counter() - t0) * 1000)
            self._stats["model satır"] += len(fresh)
            for (dl, _crop, key), res in zip(fresh, results):
                dl["res"] = res
                self._reread_cache[key] = res
            while len(self._reread_cache) > self.REREAD_CACHE:
                self._reread_cache.popitem(last=False)

        notes, shown, added = [], [], []
        pieces = [q for q in lines if q.w > 0 and q.h > 0 and (q.text or "").strip()]
        for win in wins:
            x0, y0, x1, y1 = win["box"]
            if x1 - x0 < 16 or y1 - y0 < 16:
                continue
            crop = arr[y0:y1, x0:x1, :3]
            scale = max(0.3, min(1.0, self.FIND_CORE / win["core"]))
            key = (crop.shape, zlib.crc32(np.ascontiguousarray(crop).tobytes()), round(scale, 3))
            ks = self._find_cache.get(key)
            took = -1
            if ks is None:
                tw, th = self.finder.input_size(x1 - x0, y1 - y0, scale)
                if budget["px"] and budget["px"] + tw * th > self.FIND_MAX_PX:
                    continue                               # bu okumanın bütçesi doldu
                budget["px"] += tw * th
                t0 = time.perf_counter()
                ks = self.finder.find(crop, scale)
                took = int((time.perf_counter() - t0) * 1000)
                self._stats["bulucu ms"] += took
                self._stats["bulucu pencere"] += 1
                self._find_cache[key] = ks
                while len(self._find_cache) > self.FIND_CACHE:
                    self._find_cache.popitem(last=False)
            else:
                self._find_cache.move_to_end(key)
                self._stats["bulucu önbellek"] += 1
            if trace is not None:
                shown.append([x0, y0, x1, y1, round(scale, 3), took, len(ks)])
            dets = []
            for k in ks:
                kh = k[3] - k[1]
                if not 0.3 * win["core"] <= kh <= 1.3 * max(cores[g] for g in win["groups"]) or k[2] - k[0] < 1.5 * kh:
                    continue                               # yazı boyuna uymayan leke, tek harflik parça
                full = (k[0] + x0, k[1] + y0, k[2] + x0, k[3] + y0, k[4])
                # "p": çekirdekten kestirilen yazı kutusu (hangi öbeğin satırı, hizası); asıl kutular ("t", "r")
                # öbeğin yazı boyu belli olunca kurulur (bkz. _fit_found)
                dets.append({"k": full, "p": satir_bul.text_box(full)})
            if not dets:
                continue

            def over(t: tuple, ln: OcrLine) -> float:
                """Bulunan satırın yazı kutusu ile OCR satırının yatay ortak uzunluğu (aynı hizadaysalar)."""
                bx0, by0, bx1, by1 = box(ln)
                if min(t[3], by1) - max(t[1], by0) < 0.5 * min(t[3] - t[1], by1 - by0):
                    return 0.0
                return max(0.0, min(t[2], bx1) - max(t[0], bx0))

            for dl in dets:
                best, owner = 0.0, None
                for gj, group in enumerate(groups):
                    if not group or not (gj in cand or is_real(gj)):
                        continue
                    shared = sum(over(dl["p"], ln) for ln in group if id(ln) not in by_model)
                    if shared > best:
                        best, owner = shared, gj
                dl["owner"] = owner
            # Satırın yazı boyu öbeğinin Windows'tan gelen yazı boyudur; ama bozuk okunmuş parçanın yazı boyu şişkin
            # gelebiliyor (aynı altyazının bir parçasında 33, ötekinde 40-48): iki satır ayrı boyda sayılıp altyazı
            # iki öbeğe bölünüyordu. Penceredeki şüpheli öbeklerin bütün satırlarının alt ortancası pencerenin olağan
            # yazı boyudur; ondan en çok yarım kat büyük görünen öbek de o boydadır. (Çekirdek boyu yazı boyunu
            # vermez: aynı yazıda yazı boyunun 0,5-0,95 katı arasında oynuyor.)
            pool = sorted(max(4.0, _core_height(ln)) / f for g in win["groups"] for ln in groups[g]
                          if ln.w > 0 and ln.h > 0)
            usual = max(6.0, pool[(len(pool) - 1) // 2]) if pool else win["core"]
            for dl in dets:
                c = group_core(dl["owner"]) if dl["owner"] is not None else 0.0
                dl["core"] = usual if c <= 0 or usual < c <= 1.5 * usual else c
            for gi in sorted(win["groups"], key=lambda g: cand[g]):
                core = cores[gi]
            for gi in sorted(win["groups"], key=lambda g: cand[g]):
                core = cores[gi]
                rows = [ln for ln in groups[gi] if ln.w > 0 and ln.h > 0 and id(ln) not in by_model]
                if not rows:
                    continue
                mine = [dl for dl in dets if dl["owner"] == gi and not dl.get("used")]
                free = [dl for dl in dets if dl["owner"] is None and not dl.get("used")]
                # Paragrafın sol kenarı belliyse (en soldaki satırıyla aynı yerden en az bir satırı daha başlıyorsa),
                # ondan belirgin solda başlayan bulunan satırın başına yandaki bir yazı (eşya hücresindeki fiyat:
                # "250 weight to it, while…", "40 When Health drops…") karışmıştır: kenardan başlatılır. Ortalı
                # altyazıda satırlar aynı yerden başlamaz: kenar yoktur. Parça parça okunmuş altyazıda iki parça
                # rastlantıyla alt alta gelebilir ("ne. Says he's fro…" / "nd half o what"): o zaman kenarın solunda,
                # aynı satırda başka HARFLİ parça vardır ("That's t"); fiyatın/sayının harfi yoktur. Öyleyse kırpılmaz.
                lefts = sorted(ln.x / f for ln in rows if not _price_like(ln.text))
                edge = lefts[0] if sum(1 for o in lefts if o - lefts[0] <= 0.6 * core) >= 2 else None
                for dl in mine:
                    dl.pop("edge", None)
                    k, p = dl["k"], satir_bul.text_box(dl["k"])
                    if edge is not None and p[0] < edge - core and k[2] > edge + 6.0 * core:
                        r = satir_bul.read_box(k)
                        if not any(not _price_like(q.text)
                                   and (q.x + q.w / 2) / f < edge - 0.5 * core and r[0] <= (q.x + q.w / 2) / f
                                   and r[1] <= (q.y + q.h / 2) / f <= r[3] for q in lines if q.w > 0 and q.h > 0):
                            dl["edge"] = edge
                            p = (edge, p[1], p[2], p[3])
                    dl["p"] = p
                extra: list[dict] = []
                by_y = sorted(rows, key=lambda ln: ln.y)
                first_ch = next((ch for ch in by_y[0].text if ch.isalpha()), "")
                # Eksik satır yalnızca yarım kalmış cümlenin devamı olabilir: altta, son satır cümle sonuyla
                # bitmiyorsa ("…keep you on your" / "feet for days."); üstte, ilk satır küçük harfle başlıyorsa.
                # Başlığın altındaki küçük alt başlık ("Ring Of Phantom Pain" / "Ring") cümlenin devamı değildir:
                # yazı boyu belirgin başka olan satır (çekirdek boyu 0,8-1,25 katı dışında) alınmaz.
                open_below = by_y[-1].text.rstrip()[-1:] not in _SENTENCE_END
                open_above = first_ch.islower() and gi not in ended
                if gi in ended:
                    open_below = True
                if mine and free and not open_below:
                    # Windows'un bozuk okuduğu son satır yanlışlıkla noktayla bitebilir. Örnek:
                    # "…nothing I've ever seen—might be just what you're" satırını Windows "…e no hing
                    # I've." diye verdi; cümle bitmiş sayıldı, alttaki "looking for." satırı aranmadı, şerit 0,7 sn
                    # "…what you're [ooki" okunuşunun çevirisiyle durdu. Öbeğin en alttaki bulunan satırının
                    # modelden gelen okunuşu yarım kalıyorsa cümle sürüyordur.
                    low = max(mine, key=lambda dl: dl["p"][3])
                    if low["p"][3] >= box(by_y[-1])[3] - core:
                        self._fit_found(low, low["core"], arr, gw, gh)
                        read([low])
                        rec, conf = low.pop("res", ("", 0.0))   # (asıl okuma aşağıda: kırpıntı değişebilir)
                        rec = satir_oku.clean_reading(rec)
                        if conf >= self.FIND_MIN_CONF and plausible_text(rec) \
                                and rec.rstrip()[-1:] not in _SENTENCE_END:
                            open_below = True
                if mine:
                    block = list(mine)
                    grew = True
                    while grew:
                        grew = False
                        bx0, bx1 = min(dl["p"][0] for dl in block), max(dl["p"][2] for dl in block)
                        top = min(block, key=lambda dl: dl["p"][1])
                        bottom = max(block, key=lambda dl: dl["p"][3])
                        for dl in free:
                            if any(dl is other for other in block):
                                continue
                            t = dl["p"]
                            above = t[1] < top["p"][1]
                            if not (open_above if above else open_below):
                                continue
                            ref = top if above else bottom
                            rh = ref["p"][3] - ref["p"][1]
                            gap = (top["p"][1] - t[3]) if above else (t[1] - bottom["p"][3])
                            if not 0.8 <= (t[3] - t[1]) / rh <= 1.25 or not -0.35 * rh <= gap <= 0.9 * rh:
                                continue
                            # hizalı: ortalı (altyazı), sola yaslı (açıklama) ya da öbeğin eni içinde (bölgenin
                            # kenarında kesilmiş uzun satırın altındaki kısa son satır)
                            centred = abs((t[0] + t[2]) / 2 - (bx0 + bx1) / 2) <= 1.5 * core
                            lefted = abs(t[0] - bx0) <= core and t[2] <= bx1 + 2.0 * core
                            if gi in ended and not centred:
                                continue                       # (yeni cümle: yalnızca ortalı altyazıda)
                            if not (centred or lefted or (t[0] >= bx0 - core and t[2] <= bx1 + core)):
                                continue
                            dl["above"] = above
                            dl["core"] = ref["core"]           # (cümlenin devamı: aynı yazı boyu)
                            block.append(dl)
                            extra.append(dl)
                            grew = True
                            break
                if gi in ended:
                    mine = []
                    extra = extra[:1]
                shaky = [ln for ln in rows if ln.core >= 8 and ln.h > 1.6 * ln.core and len(ln.text.split()) >= 3]
                moved = [dl for dl in free if not any(dl is other for other in extra)] if shaky else []
                for dl in mine + extra + moved:
                    self._fit_found(dl, dl["core"], arr, gw, gh)

                def sound(ln: OcrLine) -> bool:
                    """Windows bu satırı düzgün okumuş görünüyor mu (yazısı düzgün, kutusu şişkin değil, aralıklı
                    parçalardan toplanmamış)?"""
                    return plausible_text(ln.text) and not looks_garbled(ln.text) \
                        and not any(ln is s for s in shaky) and not _pieced(ln, pieces)

                # Windows'un o hizada okuduğu (kutusu şişkin olmayan) parça bulunan satırdan biraz taşıyorsa (bulucu
                # baştaki "I"yı, sondaki kısa sözcüğü almamış) kutu oraya kadar genişler. ÇOK taşıyorsa bulucu satırı
                # parça parça bulmuştur (arada bulamadığı renkli bir sözcük: "Speed for every 25% of Max" | [Health]
                # | "missing."; noktaların ardındaki geniş boşluk: "I'll warn you now..." | "Once you try…"): satır
                # eskisi gibi Windows'un kutusundan okunur. Windows'un TEK ve düzgün satırıyla aynı yerdeyse (uçları
                # en çok 0,8 yazı boyu oynuyor) Windows satırı doğru bulmuştur: o da eskisi gibi okunur.
                tol = 0.8 * core
                kept = []
                for dl in mine:
                    t = dl["t"]
                    # (hem parçalar hem öbeğin satırları: öbek, aralıklı parçaları tek satır saymış olabilir; başka
                    # öbeğe düşmüş parça da aynı satırın başı olabilir)
                    near = [q for q in pieces if over(t, q) > 0 and not _inflated(q) and not _price_like(q.text)]
                    near += [ln for ln in rows if over(t, ln) > 0 and not any(ln is s for s in shaky)]
                    if near:
                        u0, u1 = min(q.x for q in near) / f, max(q.x + q.w for q in near) / f
                        reach = self.FIND_UNION * core
                        if (t[0] > u0 + reach and "edge" not in dl) or t[2] < u1 - reach:
                            continue
                        if t[0] > u0 or t[2] < u1:
                            self._fit_found(dl, dl["core"], arr, gw, gh, span=(u0, u1))
                            t = dl["t"]
                    dl["under"] = under = [ln for ln in rows if over(t, ln) > 0]
                    if len(under) == 1 and sound(under[0]):
                        u0, u1 = under[0].x / f, (under[0].x + under[0].w) / f
                        if abs(t[0] - u0) <= tol and abs(t[2] - u1) <= tol:
                            continue
                    kept.append(dl)
                mine = kept
                read(mine + extra + moved)
                accepted, new_rows, replaced = [], [], set()
                for kind, dls in (("satır", mine), ("ek", extra), ("yer", moved)):
                    for dl in dls:
                        rec, conf = dl.get("res", ("", 0.0))
                        rec = satir_oku.clean_reading(rec)
                        r = dl["r"]
                        inside = sorted((q for q in pieces
                                         if r[0] <= (q.x + q.w / 2) / f <= r[2]
                                         and r[1] <= (q.y + q.h / 2) / f <= r[3]), key=lambda q: q.x)
                        win_text = " ".join(q.text.strip() for q in inside)
                        target = None
                        if kind == "yer":
                            target = max(shaky, key=lambda ln: similarity(normalize_for_compare(rec),
                                                                          normalize_for_compare(ln.text)))
                            if id(target) in replaced:
                                continue
                        ok = self._accept_found(kind, win_text, rec, conf, known, target.text if target else "",
                                                below=kind == "ek" and not dl.get("above"))
                        text = ""
                        if ok:
                            # Windows aynı harfleri okuduysa okunuşu modelinkiyle birleştirilir (boşluklar, harf
                            # boyu, tırnak ve tire biçimi ondan); parça parça ya da bozuk okuduysa birleştirme
                            # modelin doğru okuduğunu bozar ("That's t" + "ne. Says…" ile "That's the one. Says…" →
                            # "That's t one."): o zaman modelin okunuşu olduğu gibi alınır.
                            base = target.text if target else win_text
                            a, b = satir_oku._plain(base), satir_oku._plain(rec)
                            alike = bool(a) and difflib.SequenceMatcher(None, a, b,
                                                                        autojunk=False).ratio() >= self.FIND_MERGE
                            text = satir_oku.split_glued(satir_oku.merge_reading(base, rec) if alike else rec, known)
                            if known is not None and alike:
                                fixed = sozcukler.pick_known(text, base)       # bkz. eski yoldaki aynı kural
                                self._stats["sözcüğü Windows'tan"] += fixed != text
                                text = fixed
                            ok = bool(text.strip())
                        if ok and kind == "satır":
                            under = dl["under"]
                            if len(satir_oku._plain(text)) < 0.8 * len(satir_oku._plain(win_text)):
                                # Windows'un orada okuduğundan belirgin kısa: bulucu satırın bir kısmını bulamamış
                                ok = False
                            elif under and all(sound(ln) for ln in under) \
                                    and not _better_reading(win_text, text, known):
                                # Windows satırı düzgün okumuş ve bulucunun kutusundan gelen okunuş ondan iyi değil:
                                # satır olduğu gibi kalır, eskisi gibi Windows'un kutusundan okunur
                                ok = False
                        if ok and kind == "ek":
                            # Eksik satır cümlenin devamıdır: ya cümle sonuyla biter ("feet for days.", "looking
                            # for.") ya da birkaç sözcüktür. Başlığın altındaki tek sözcüklük tür adı ("Ring") değil.
                            words = len(text.split())
                            if dl.get("above"):
                                ok = words >= 4
                            elif gi in ended:
                                # Biten cümlenin ardından gelen yeni cümle: baştan sona düzgün bir cümle olmalı
                                ok = conf >= self.FIND_SURE_CONF and words >= 3 and text.rstrip()[-1:] in ".!?…\"" \
                                    and not next((ch for ch in text if ch.isalpha()), "a").islower() \
                                    and _scrap_counts(text, known)[0] == 0 and _unknown_words(text, known) <= 1
                            else:
                                # (küçük harfle başlayan, bütün sözcükleri bilinen iki üç sözcük de cümlenin
                                # devamıdır, sonunda nokta olmasa da: "…for a very long time and" / "nobody ever came")
                                ok = words >= 4 or text.rstrip()[-1:] in _SENTENCE_END or (
                                    words >= 2 and conf >= self.FIND_SURE_CONF and known is not None
                                    and text.lstrip()[:1].islower() and _unknown_words(text, known) == 0)
                        if trace is not None:
                            notes.append([win_text if kind != "yer" else target.text, rec, round(float(conf), 3),
                                          bool(ok), kind])
                        if not ok:
                            continue
                        t = dl["t"]
                        tx0, ty0, tx1, ty1 = max(0.0, t[0]), max(0.0, t[1]), min(float(gw), t[2]), min(float(gh), t[3])
                        row = OcrLine(text, tx0 * f, ty0 * f, (tx1 - tx0) * f, (ty1 - ty0) * f, dl["core"] * f,
                                      _reader_dot(target.text if target else win_text, text))
                        by_model.add(id(row))
                        new_rows.append(row)
                        accepted.append(dl)
                        dl["used"] = True
                        dl["text"] = text
                        if target is not None:
                            replaced.add(id(target))
                        # (kutusu şişkin bozuk satır, yazısından geniş de olabilir: "weep your aboutyov=" 564
                        # piksel, asıl satır "Keep your wits about you." onun solundan başlıyor)
                        replaced.update(id(ln) for ln in dl.get("under", ()))
                        self._stats["bulunan satır"] += 1
                        self._stats["bulunan eksik satır"] += kind == "ek"
                        self._stats["bulunan yer"] += kind == "yer"
                if not accepted:
                    continue

                def covered(ln: OcrLine) -> bool:
                    """Bu OCR satırının çoğu, kabul edilen bulunan satırların okunan yerinde mi kalıyor? (Kutusu
                    şişkin gelen bozuk satır da: "weep your aboutyov=" 184 piksel boyunda, asıl satır 48.)"""
                    bx0, by0, bx1, by1 = box(ln)
                    shared = 0.0
                    for dl in accepted:
                        r = dl["r"]
                        if min(r[3], by1) - max(r[1], by0) >= 0.5 * min(by1 - by0, r[3] - r[1]):
                            shared += max(0.0, min(r[2], bx1) - max(r[0], bx0))
                    return shared >= 0.6 * (bx1 - bx0)

                def echoed(ln: OcrLine) -> bool:
                    """Kutusu şişkin bu satır, kabul edilen bulunan satırın yazısının bir parçası mı? ("oon't be a
                    stranger." 118 piksel boyunda, bir satır yukarıdan başlıyor; asıl satır "Take care, young 'un.
                    Don't be a stranger." bulundu: şişkin kutu ayrı şerit olmasın.)"""
                    if not (ln.core >= 8 and ln.h > 1.6 * ln.core):
                        return False
                    a = satir_oku._plain(ln.text)
                    if len(a) < 6:
                        return False
                    bx0, by0, bx1, by1 = box(ln)
                    for dl in accepted:
                        r = dl["r"]
                        if min(r[2], bx1) <= max(r[0], bx0) or min(r[3], by1) <= max(r[1], by0):
                            continue
                        sm = difflib.SequenceMatcher(None, a, satir_oku._plain(dl["text"]), autojunk=False)
                        if sum(m.size for m in sm.get_matching_blocks()) >= 0.75 * len(a):
                            return True
                    return False

                for group in groups:
                    group[:] = [ln for ln in group if id(ln) in by_model
                                or not (id(ln) in replaced or covered(ln) or echoed(ln))]
                groups[gi][:] = sorted(groups[gi] + new_rows, key=lambda ln: (ln.y, ln.x))
                added.extend(new_rows)
        if trace is not None and shown:
            trace.append({"okuma": "bulucu", "olcek": round(f, 4), "pencereler": shown,
                          "satirlar": _lines_json(added), "model": notes})

    def _reread_lines(self, lines: list[OcrLine], bgra: bytes, gw: int, gh: int, factor: float,
                      trace: list | None = None) -> list[OcrLine]:
        """Cümle satırlarını tam çözünürlükteki görüntüden modelle (satir_oku) bir daha okur.

        Windows OCR'ın satırları paragraflara toplanır; en az üç sözcüklü (ya da sayı içeren) paragrafların her
        satırı, yanında devam eden yazıya kadar uzatılıp (okunamamış kalın sayı, düşmüş ilk harf, satırın okunmamış
        sonu) modele verilir. Güvenilir okunuş Windows'unkiyle birleştirilir (satir_oku.merge_reading). Başlık,
        düğme, fiyat gibi kısa yazılar olduğu gibi kalır. Dönen satırlar paragraf satırlarıdır (parçaları birleşmiş)."""
        groups = _paragraph_groups(lines)
        if not groups or factor <= 0:
            return lines
        arr = np.frombuffer(bgra, dtype=np.uint8).reshape(gh, gw, 4)
        # Windows satırın yalnızca bir parçasını okuduysa modelin okuduğu gerisi de alınır; o kısım sözcük
        # listesiyle denetlenir (liste yoksa ya da kapalıysa alınmaz: bkz. satir_oku.extends_reading)
        known = sozcukler.known if self.cfg.get("screen.word_check", True) and sozcukler.available() else None
        by_model: set[int] = set()
        if self._finder_on():
            # Yeri ya da bütünlüğü şüpheli satırlar önce yazı bulucu modelle bulunur (bkz. _find_rows)
            try:
                self._find_rows(lines, groups, arr, gw, gh, factor, known, by_model, trace)
                self._finder_errors = 0
            except Exception:
                self._finder_errors += 1
                if self._finder_errors >= 3:
                    log.warning("Satır bulucu üst üste hata verdi; kapatıldı (satırların yeri Windows OCR'dan)",
                                exc_info=True)
                    self.cfg.set("screen.line_finder", False, save=False)
                else:
                    log.warning("Satır bulucu hata verdi; bu okumada kullanılmadı", exc_info=True)
        jobs = []
        for gi, group in enumerate(groups):
            if not _sentence_rows(group):
                continue                                   # başlık, düğme ("SPC Buy"), tek sözcük, fiyat sırası
            text = join_lines(group)
            digit = any(ch.isdigit() for ch in text)
            bad = _token_counts(text)[1]
            for ri, ln in enumerate(group):
                if ln.w <= 0 or ln.h <= 0 or not (ln.text or "").strip() or id(ln) in by_model:
                    continue                               # (bulucunun satırı zaten modelle okundu)
                words = ln.text.split()
                urgent = digit or bad > 0 or words[-1].lower().strip(",;") in _DANGLING
                jobs.append((0 if urgent else 1, -len(ln.text), gi, ri))
        if not jobs and not by_model:
            return [ln for group in groups for ln in group]
        jobs.sort()
        todo = []          # (grup, satır, kırpıntı, yeni x0, yeni x1, anahtar, sonuç, kırpıldı mı)
        cached = fresh_n = 0
        for _prio, _neg, gi, ri in jobs[:self.REREAD_SCAN]:
            group = groups[gi]
            ln = group[ri]
            core = max(4.0, _core_height(ln)) / factor
            x0, x1 = ln.x / factor, (ln.x + ln.w) / factor
            y0, y1 = ln.y / factor, (ln.y + ln.h) / factor
            first = ln.text.strip()[:1]
            broken = first.islower() or (not first.isalnum() and first not in "\"'“‘([") \
                or _clipped_clitic(ln.text)
            # Paragrafın sol kenarı: öteki satırlardan en az ikisinin başladığı yer (yoksa en soldaki satır)
            others = sorted(r.x / factor for k, r in enumerate(group) if k != ri)
            edge = next((v for v in others if sum(1 for o in others if abs(o - v) <= 0.6 * core) >= 2), None)
            left = min([x0] + others) if edge is None else edge
            indent = x0 - left
            aligned = sum(1 for r in group if abs(r.x / factor - left) <= 0.6 * core)
            clipped = False
            if edge is not None and x0 < edge - 1.5 * core and x1 > edge + 6 * core:
                # Satır paragrafın soluna taşıyor: başına yandaki düğmenin yazısı karışmış ("Buy TARRED entities,
                # dealing…": satıcı ekranında kutunun solundaki "Buy"). Paragrafın kenarından itibaren okunur.
                x0, clipped, max_left = edge, True, 0.0
            elif indent >= 0.8 * core and (aligned >= 2 or broken):
                max_left = min(14.0, indent / core + 0.4)      # paragrafın sol kenarına kadar (". Lasts 20s")
            elif broken and ri == 0:
                max_left = 6.0                                 # altyazının düşmüş ilk harfleri ("ou know?")
            else:
                max_left = 0.0
            m = int(0.45 * core) + 1
            ry0, ry1 = max(0, int(y0)), min(gh, int(y1) + 1)
            by0, by1 = max(0, ry0 - m), min(gh, ry1 + m)
            sx0, sx1 = max(0, int(x0 - (max_left + 1) * core)), min(gw, int(x1 + 46 * core))
            if ry1 - ry0 < 4 or int(x1) - int(x0) < 4:
                continue
            low = arr[by0:by1, sx0:sx1, :3].min(axis=2)
            ex0, ex1 = satir_oku.ink_extent(low, int(x0) - sx0, int(x1) + 1 - sx0, core, max_left=max_left,
                                            max_right=45.0, inner=(ry0 - by0, ry1 - by0))
            ex0, ex1 = ex0 + sx0, ex1 + sx0
            cx0, cx1 = max(0, int(ex0 - 0.35 * core)), min(gw, int(ex1 + 0.35 * core) + 1)
            cy0, cy1 = max(0, int(y0 - 0.2 * core)), min(gh, int(y1 + 0.2 * core) + 1)
            crop = arr[cy0:cy1, cx0:cx1, :3]
            key = (crop.shape, zlib.crc32(np.ascontiguousarray(crop).tobytes()))
            hit = self._reread_cache.get(key)
            if hit is not None:
                self._reread_cache.move_to_end(key)
                cached += 1
            elif fresh_n >= self.REREAD_MAX:
                continue                                   # bu okumanın bütçesi doldu: sonraki okumada
            else:
                fresh_n += 1
            todo.append([gi, ri, crop, ex0 * factor, ex1 * factor, key, hit, clipped])
        fresh = [t for t in todo if t[6] is None]
        if fresh:
            t0 = time.perf_counter()
            try:
                results = self.reader.read([t[2] for t in fresh])
                self._reader_errors = 0
            except Exception:
                results = [("", 0.0)] * len(fresh)
                self._reader_errors = getattr(self, "_reader_errors", 0) + 1
                if self._reader_errors >= 3:
                    # üst üste üç kez: bu oturumda bir daha denenmez (her okumada hata günlüğü ve gecikme olmasın)
                    log.warning("Satır okuyucu üst üste hata verdi; kapatıldı (yalnızca Windows OCR)", exc_info=True)
                    self.cfg.set("screen.line_reader", False, save=False)
                else:
                    log.warning("Satır okuyucu hata verdi; bu okumada Windows OCR kullanıldı", exc_info=True)
            self._stats["model ms"] += int((time.perf_counter() - t0) * 1000)
            self._stats["model satır"] += len(fresh)
            for t, res in zip(fresh, results):
                t[6] = res
                self._reread_cache[t[5]] = res
            while len(self._reread_cache) > self.REREAD_CACHE:
                self._reread_cache.popitem(last=False)
        self._stats["model önbellek"] += cached
        notes = []
        for gi, ri, _crop, nx0, nx1, _key, (rec, conf), clipped in todo:
            ln = groups[gi][ri]
            win_ok = plausible_text(ln.text) and not looks_garbled(ln.text)
            accepted = satir_oku.accept_reading(ln.text, rec, conf, win_ok, self.REREAD_MIN_CONF, known=known)
            if accepted:
                merged = satir_oku.merge_reading(ln.text, rec)
                if known is not None:
                    # Modelin bozduğu sözcük, Windows'un okunuşunda düzgünse o alınır: bir kayıtta
                    # Windows "looking for." okurken model "Jooking for." (güven 0,99) okudu ve modelinki geçti.
                    fixed = sozcukler.pick_known(merged, ln.text)
                    self._stats["sözcüğü Windows'tan"] += fixed != merged
                    merged = fixed
                x0 = nx0 if clipped else min(ln.x, nx0)
                x1 = max(ln.x + ln.w, nx1)
                groups[gi][ri] = OcrLine(merged, x0, ln.y, x1 - x0, ln.h, ln.core, _reader_dot(ln.text, merged))
                by_model.add(id(groups[gi][ri]))
                self._stats["model düzeltme"] += merged != ln.text
                if known is not None and not satir_oku.accept_reading(ln.text, rec, conf, win_ok, self.REREAD_MIN_CONF):
                    self._stats["model uzatma"] += 1       # eski kuralla reddedilirdi: satırın gerisi modelden
            if trace is not None:
                notes.append([ln.text, rec, round(conf, 3), bool(accepted)])
        rows = _drop_covered_rows([ln for group in groups for ln in group], by_model, known)
        before = len(rows)
        rows = _join_overlapping_rows(rows, by_model)
        self._stats["model birleşen parça"] += before - len(rows)
        if trace is not None:
            trace.append({"okuma": "model", "olcek": round(factor, 4), "satirlar": _lines_json(rows), "model": notes})
        return rows

    GAP_READS = 6   # bir okumada en çok bu kadar boşluk ayrıca okunur

    def _fill_gaps(self, lines: list[OcrLine], bgra: bytes, gw: int, gh: int, factor: float,
                   trace: list | None = None) -> list[OcrLine]:
        """Okunamamış kalın sayının boşluğunu (bkz. _number_gaps) tek başına, büyütülüp beyaz yazı olarak bir daha
        okur; sayı çıkarsa satırına eklenir. Örnek: "Increases FIRE damage by 15% and FIRE Resistance by
        20." -> "ATEŞ hasarını ve ATEŞ Direncini 20 artırır"; "%15", "%25", "5 sn" gibi sayılar çeviride yoktu."""
        if not self.cfg.get("screen.fill_gaps", True) or factor <= 0:
            return lines
        gaps = _number_gaps(lines, gw * factor)
        if not gaps:
            return lines
        added = []
        for gap in gaps[:self.GAP_READS]:
            try:
                ln = self._read_gap(bgra, gw, gh, factor, gap)
            except Exception:
                log.debug("Boşluk okunamadı", exc_info=True)
                continue
            if ln is not None:
                added.append(ln)
        if trace is not None:
            trace.append({"okuma": "boşluk", "olcek": round(factor, 4), "satirlar": _lines_json(added),
                          "bosluklar": [[round(float(v), 1) for v in g[:5]] + [bool(g[5])] for g in gaps]})
        self._stats["boşluk doldu"] += len(added)
        return lines + added

    def _read_gap(self, bgra: bytes, gw: int, gh: int, factor: float, gap: tuple) -> OcrLine | None:
        x0, y0, x1, y1, core, trailing = gap
        hh = max(1.0, y1 - y0)
        m = 0.15 * core
        X0, X1 = max(0, int((x0 - m) / factor)), min(gw, int((x1 + m) / factor) + 1)
        Y0, Y1 = max(0, int((y0 - 0.3 * hh) / factor)), min(gh, int((y1 + 0.3 * hh) / factor) + 1)
        if X1 - X0 < 4 or Y1 - Y0 < 4:
            return None
        arr = np.frombuffer(bgra, dtype=np.uint8).reshape(gh, gw, 4)[Y0:Y1, X0:X1]
        mx = arr[..., :3].max(axis=2)
        med = int(np.median(mx))
        if int(np.percentile(mx, 99)) - med < 40:
            return None                                    # boşlukta yazı yok
        if trailing:
            # satır sonundaki sayı satırın hemen ardından başlar; uzaktaki parlaklık yandaki simgenin kenarıdır
            # (Gul Serum: "Lasts"ın sağında eşya simgesinden "7" okunuyordu)
            cols = ((mx.astype(np.int16) - med) > 40).any(axis=0)
            if int(np.argmax(cols)) > (m + 1.3 * core) / factor:
                return None
        ch, cw = arr.shape[:2]
        img = whiteness_bgra(np.ascontiguousarray(arr).tobytes(), cw, ch)
        up = 3 if ch < 30 else (2 if ch < 70 else 1)
        if up > 1:
            img, cw, ch = upscale_bgra(img, cw, ch, up)
        pad = 16                                           # OCR kenara dayalı yazıyı iyi okumuyor: beyaz kenar
        canvas = np.full((ch + 2 * pad, cw + 2 * pad, 4), 255, dtype=np.uint8)
        canvas[pad:pad + ch, pad:pad + cw] = np.frombuffer(img, dtype=np.uint8).reshape(ch, cw, 4)
        self._stats["boşluk okuması"] += 1
        found = self.ocr.recognize(canvas.tobytes(), cw + 2 * pad, ch + 2 * pad)
        parts = []
        for ln in sorted(found, key=lambda ln: ln.x):
            sx = (X0 + (ln.x + ln.w / 2 - pad) / up) * factor   # satırın ortası, ilk okumanın ölçeğinde
            if x0 - 0.1 * core <= sx <= x1 + 0.1 * core:
                parts.append(ln.text or "")
        text = _gap_tokens(" ".join(parts), trailing)
        if not text:
            return None
        if trailing:
            nx = x0 + 0.3 * core
            nw = min(x1 - nx, max(core, 0.62 * core * len(text)))
        else:
            nx, nw = x0 + 0.1 * core, max(1.0, (x1 - x0) - 0.2 * core)
        return OcrLine(text, nx, y0, nw, y1 - y0, core)

    def _for_translation(self, text: str) -> str:
        """Yazının çeviriye giden hâli: birimler açık yazılır ("60s" → "60 seconds"), sözcük listesi kullanılıyorsa
        kesme imi okunmamış kısaltmalar ("nothing Ive ever seen" → "I've"; "itll" → "it'll") ve tek
        harfi karıştırılmış sözcükler ("Trayeler" → "Traveler") düzeltilir (bkz. sozcukler.fix_i_forms,
        fix_apostrophes, fix_confusions). Çift kısa tire uzun tire olur ("seen--might" → "seen—might":
        Windows ve satır okuyucu model aynı tireyi başka okuyor; aynı cümle bellekte iki kez durmasın, iki kez
        istenmesin). Şeridin yazısı (okunuş) olduğu gibi kalır."""
        text = _DOUBLE_HYPHEN.sub("\u2014", spell_out_units(text))
        if self._word_merge() is not None:
            fixed = sozcukler.fix_apostrophes(sozcukler.fix_i_forms(text))
            if fixed != text:
                self._stats["düzeltilen kısaltma"] += 1
                text = fixed
            # "Trayeler" → "Traveler", "Jike" → "like"; oyun sözlüğündeki adlara dokunulmaz
            gloss = self._game_terms(self.cfg.get("incoming_target") or "tr")
            fixed = sozcukler.fix_confusions(text, gloss.words() if gloss is not None else None)
            if fixed != text:
                self._stats["düzeltilen harf"] += 1
                text = fixed
        return text

    def _game_terms(self, target: str):
        """Oyun sözlüğü (bkz. oyun_sozlugu.py); kapalıysa ya da çeviri dili Türkçe değilse None."""
        if not self.cfg.get("translator.game_glossary", True) or (target or "").split("-")[0].lower() != "tr":
            return None
        gloss = self._gloss
        if gloss is None:
            base = oyun_sozlugu.SHIPPED_FILE
            try:
                user = pathlib.Path(self.cfg.path).with_name(oyun_sozlugu.GameGlossary.USER_FILE)
            except Exception:
                user = None
            gloss = self._gloss = oyun_sozlugu.GameGlossary(str(base), str(user) if user else None)
        try:
            gloss.refresh(time.monotonic())
            finder = self.name_finder()
            if finder is not None:                 # programın bu oyunda bulduğu adlar da sözlüğe katılır
                state = (self.current_game(), finder.version)
                if state != self._names_state:
                    self._names_state = state
                    gloss.set_found(finder.names(state[0]))
            elif self._names_state is not None:
                self._names_state = None
                gloss.set_found(())
        except Exception:                          # (sözlük yardımcıdır: sorun çıkarsa çeviri her zamanki yoldan)
            log.debug("Oyun sözlüğü okunamadı", exc_info=True)
            return None
        return gloss if len(gloss) else None

    def name_finder(self):
        """Oyunun adlarını bulan nesne (bkz. ad_bul.py); ayar kapalıysa None. Sözlük penceresi de bunu kullanır."""
        if not self.cfg.get("translator.auto_names", True):
            return None
        with self._names_lock:
            finder = self._names
            if finder is None:
                try:
                    path = pathlib.Path(self.cfg.path).with_name(ad_bul.FILE)
                except Exception:
                    path = None
                finder = self._names = ad_bul.NameFinder(str(path) if path else None)
        return finder

    def current_game(self) -> str:
        """İzlenen programın (oyunun) anahtarı; bilinmiyorsa "genel"."""
        try:
            return ad_bul.game_key(self.front.watched_name())
        except Exception:
            return ad_bul.UNKNOWN_GAME

    def _note_names(self, text: str, gloss) -> None:
        """Çeviriye giden temiz yazıdaki uydurma adlara bakar (bkz. ad_bul.NameFinder.observe)."""
        finder = self.name_finder()
        if finder is None or not plausible_text(text) or looks_garbled(text):
            return
        try:
            exe = self.front.watched_name()
            if finder.observe(ad_bul.game_key(exe), text, gloss.words(), exe=exe):
                self._stats["bulunan ad"] += 1
            else:
                finder.flush()
        except Exception:
            log.debug("Oyunun adlarına bakılamadı", exc_info=True)

    def _tr_gloss(self, text: str, target: str, gloss):
        """Çeviri + oyun sözlüğü: (çeviri, algılanan dil). Sözlük çeviriye işaret eklemez; çeviri geldikten sonra
        çevrilmiş adı geri koyar, terimin karşılığını sabitler. Bellekteki çeviri de her seferinde aynı yoldan geçer
        (sözlük dosyası değişince eski çeviriler de yeni sözlüğe uyar)."""
        def counted(value):
            for name, n in gloss.take_counts().items():
                self._stats["sözlük: " + name] += n
            return value

        if gloss is not None:
            whole = gloss.label(text)
            if whole is not None:
                return counted((whole, "en"))
            self._note_names(text, gloss)
        result = self.translator.translate(text, target, "auto", persist=True)
        raw = result[0] if result else ""         # (belleğe yazılan hâli: çeviren hizmet bununla bulunur)
        if result and result[0] and _INVISIBLE.search(result[0]):
            # Google bazen sözcüklerin arasına genişliği sıfır olan boşluk koyuyor ("Gri \u200b\u200bSağlığa"):
            # şeritte görünmez ama sözlük eşleşmesini ve yazının enini bozar
            result = (_INVISIBLE.sub("", result[0]), result[1])
        if gloss is None or not result or not result[0]:
            return result
        try:
            by = self.translator.engine_of(text, target, raw)
        except Exception:                          # (sözlük yardımcıdır: çeviren bilinmiyorsa eskisi gibi)
            by = None
        try:
            # Adın karşılığı, cümleyi ÇEVİREN hizmetten öğrenilir (bkz. Translator.renderings)
            if isinstance(by, str):
                fixed = gloss.apply(text, result[0], lambda en: self.translator.renderings(en, target, by=by))
            else:
                fixed = gloss.apply(text, result[0], lambda en: self.translator.renderings(en, target))
        except Exception:
            log.debug("Oyun sözlüğü uygulanamadı", exc_info=True)
            return result
        return counted((fixed, result[1]) if fixed != result[0] else result)

    def _tr_one(self, text: str):
        """Tek bir yazının çevirisi: (çeviri, algılanan dil). Süresi tanı için sayılır."""
        t0 = time.perf_counter()
        try:
            raw, text, target = text, self._for_translation(text), self.cfg.get("incoming_target") or "tr"
            if isinstance(self.translator, Translator):
                # ekrandaki oyun yazısı: çevirisi diske de yazılır, sonraki açılışta anında gelir
                gloss = self._game_terms(target)
                grown = self._grown_from(raw, time.monotonic())
                if grown is not None and self.translator.cached(text, target) is None:
                    # Az önce gösterilen altyazıya cümle eklendi: gösterilen çeviri (bellekten) + eklenenin
                    # çevirisi. Birleşimi belleğe yazılır: aynı yazı yeniden istenince gösterilmiş olan gelsin.
                    old, rest, _full = grown
                    first = self._tr_gloss(self._for_translation(old), target, gloss)
                    second = self._tr_gloss(self._for_translation(rest), target, gloss)
                    if first[0] and second[0]:
                        joined = (first[0].rstrip() + " " + second[0].lstrip(), first[1] or second[1])
                        self.translator.remember(text, target, joined, persist=True)
                        self._stats["eklenen cümle"] += 1
                        return joined
                return self._tr_gloss(text, target, gloss)
            return self.translator.translate(text, target, "auto")
        finally:
            took = time.perf_counter() - t0
            self._stats["çeviri ms"] += int(took * 1000)
            self._stats["çeviri isteği"] += 1
            self._stats["en uzun çeviri ms"] = max(self._stats["en uzun çeviri ms"], int(took * 1000))

    def _fast_mode(self) -> bool:
        """Çevirmen "hızlı" kipte mi (önce bilgisayardaki model, ardından çevrim içi; bkz. Translator)?"""
        fast = getattr(self.translator, "fast", None)
        try:
            return callable(fast) and fast() is True and callable(getattr(self.translator, "translate_quick", None))
        except Exception:
            return False

    def _tr_live(self, text: str, ask_online=None):
        """Canlı şeridin çevirisi: ((çeviri, algılanan dil), kesin mi). Hızlı kipte önbellekte olmayan yazı önce
        bilgisayardaki modelle çevrilir (kesin değil): şeridi hemen konur; çevrim içi çevirisi de modelle AYNI ANDA
        istenir (ask_online; bkz. _tr_refine) ve gelince yerine geçer (bkz. _live_refined). Öteki kiplerde olağan
        çeviri (kesin)."""
        if not self._fast_mode():
            return self._tr_one(text), True
        t0 = time.perf_counter()
        final = True
        try:
            result, final = self.translator.translate_quick(
                self._for_translation(text), self.cfg.get("incoming_target") or "tr", "auto", persist=True,
                before_model=ask_online)
            return result, bool(final)
        finally:
            took = int((time.perf_counter() - t0) * 1000)
            self._stats["çeviri ms"] += took
            self._stats["çeviri isteği"] += 1
            self._stats["en uzun çeviri ms"] = max(self._stats["en uzun çeviri ms"], took)
            if not final:
                self._stats["hızlı çeviri"] += 1
                self._stats["hızlı çeviri ms"] += took

    def _tr_refine(self, text: str):
        """Hızlı kip: modelin çevirisi ekrandayken istenen asıl (çevrim içi) çeviri. Olmazsa hata fırlatır; modelin
        çevirisi kalır."""
        t0 = time.perf_counter()
        try:
            return self.translator.translate(self._for_translation(text), self.cfg.get("incoming_target") or "tr",
                                             "auto", persist=True, only_online=True)
        finally:
            self._stats["düzeltme ms"] += int((time.perf_counter() - t0) * 1000)
            self._stats["düzeltme isteği"] += 1

    def _translate_blocks(self, blocks: list[Block], skipped: list | None = None) -> list[dict]:
        """Öbekleri çevirir. Türkçe olanlar, çevirisi aynı kalanlar (ad, sayı) ve beklenmeyen dildekiler atlanır;
        skipped verilirse bilerek atlananların metni oraya eklenir (çevrilemeyenler eklenmez, yeniden denenir)."""
        if not blocks:
            return []
        errors: list[Exception] = []

        def one(text: str):
            try:
                return self._tr_one(text)
            except Exception as exc:  # bir öbek çevrilemedi: diğerleri yine gösterilsin
                errors.append(exc)
                return "", ""
        if len(blocks) == 1:
            results = [one(blocks[0].text)]
        else:
            results = list(self._pool().map(one, [b.text for b in blocks]))
        if errors and len(errors) == len(blocks):
            raise errors[0]
        return self._tr_filter(blocks, results, skipped)

    def _tr_filter(self, blocks: list[Block], results: list, skipped: list | None) -> list[dict]:
        """Çevirilerden şerit öbekleri; atlananlar (Türkçe, aynı kalan, beklenmeyen dil) skipped'e yazılır."""
        target = self.cfg.get("incoming_target") or "tr"
        base = target.split("-")[0].lower()
        wanted = self.cfg.get("screen.inplace_languages") or []
        if not wanted:
            wanted = [(self.cfg.get("ocr_language") or "en-US"), "en"]
        allowed = {str(c).split("-")[0].lower() for c in wanted}
        out = []
        for b, (translation, detected) in zip(blocks, results):
            lang = (detected or "").split("-")[0].lower()
            if not translation and not detected:
                continue                                   # çevrilemedi (ağ hatası): sonra yeniden denenir
            if not translation or lang == base or (lang and lang not in allowed) \
                    or normalize_for_compare(translation) == normalize_for_compare(b.text):
                if skipped is not None:
                    skipped.append(normalize_for_compare(b.text))
                continue
            out.append({"text": b.text, "translation": translation,
                        "rect": (int(round(b.x)), int(round(b.y)), int(round(b.w)), int(round(b.h))),
                        "line_h": float(b.line_h)})
        return out

    def _inplace_once(self, rect) -> None:
        x, y, w, h = rect
        bgra, gw, gh = self.grabber.grab(x, y, w, h)
        self.last_capture_black = is_black(bgra, gw, gh)
        if self.last_capture_black:
            log.warning("Yakalanan görüntü simsiyah (%s)", self.grabber.last_backend)
            self.on_blocks(rect, [], False, None)
            return
        blocks = self._translate_blocks(self._ocr_blocks(rect, bgra, gw, gh, dual=True))   # tek sefer: en iyi okuma
        self.on_blocks(rect, blocks, False, None)

    # --- canlı çeviri -----------------------------------------------------------------------
    # Ekran saniyede ~10 kez ucuzca karşılaştırılır (her 4. piksel, 64 piksellik kareler). Yalnızca değişen
    # yatay şeritler (ör. yeni altyazı, açılan eşya kutusu) okunur; yazısı değişmeyen şeritler yerinde kalır,
    # kaybolan yazının şeridi okunur okunmaz kalkar. Sürekli kıpırdayan yerler (konuşan karakter) seyrek okunur;
    # ama oraya beyaz bir yazı gelir ya da oradan giderse (altyazı) hemen okunur.
    LIVE_TILE = 64          # değişiklik karesi (ekran pikseli)
    LIVE_STEP = 4           # karşılaştırmada her 4. piksel
    LIVE_DIFF = 3.0         # bir karenin "değişti" sayılması için ortalama fark (0-255); küçük yazı da yakalansın
    LIVE_WHITE = 170        # bu açıklıktan beyaz/açık gri pikseller yazı sayılır (altyazı, açıklama)
    LIVE_WHITE_FLIPS = 8    # bir karede bu kadar yazı pikseli belirir/kaybolursa "yazı değişti"
    LIVE_FLIP_MIN = 6       # ... ve pikselin açıklığı en az bu kadar değiştiyse (eşikte titreşen piksel sayılmaz)
    LIVE_HOT_GAP = 1.0      # yalnızca kıpırdayan yerler değiştiyse okuma aralığı (sn)
    LIVE_RECHECK = 0.3      # yeni yazı bulunca o şeridi bir kez daha okuma (yavaşça beliren yazı yarım okunmasın)
    LIVE_RETRY = 0.4        # yeni beyaz yazı belirdiği hâlde okunamadıysa o yer bu kadar sonra bir daha okunur
    DOUBT_RECHECK = 0.2     # bozuk parçalı okunan yeni cümle, çevirisi beklenmeden bu kadar sonra bir daha okunur
    DOUBT_EVERY = 0.6       # ... en çok bu kadar sürede bir (kıpırdayan yerdeki yazı oyunu boşuna yormasın)
    DOUBT_WORDS = 4         # ... en az bu kadar sözcüklü yazı (etiket, ad değil: cümle)
    LIVE_QUIET = 2.0        # okunup yazı çıkmayan beyaz kıpırtı (kılıç, fener) bu kadar okunmaz
    LIVE_QUIET_LONG = 4.0   # üst üste EMPTY_MUTE kez boşuna okunan yer bu kadar okunmaz
    EMPTY_MUTE = 3
    LIVE_QUIET_HOT = 3.0    # hep kıpırdayan, okununca yazı çıkmayan yer (karakter, ağaç) bu kadar okunmaz
    LIVE_CALM = 0.35        # uzun vadeli ısısı bundan düşük kare "durgun zemin": oradaki aydınlanma beliren yazıdır
    LIVE_WHITE_CALM = 0.03  # yazı pikseli ısısı (çok uzun vadeli) bundan düşük kare: orada uzun süredir yazı kıpırdamadı
    LIVE_STEADY = 0.8       # bu kadar sık değişen kare "hep kıpırdıyor" (karakterin kendisi; gezilen kutu değil)
    # Remnant 2'de açıklama yazısı soluk gri (en parlak ~111), yalnızca sayılar beyaz.
    # Beyaz yazıya göre bakıldığı için önce sayıların çevresi okunuyor, satırın başı kesik kalıyordu; kutu daha
    # belirirken (yarı saydamken) de okunuyordu. Artık "son okunandan farklı ve şu an kıpırdamayan" yer okunur.
    LIVE_STILL = 0.6        # karenin bu bakıştaki ortalama farkı bundan azsa orası şu an kıpırdamıyor
    LIVE_BURSTY = 0.6       # uzun vadeli ısısı bundan düşük kare ara sıra değişir (açılan kutu); üstü hep kıpırdar
    GROW_TILES = 320        # okunacak yere katılan "birlikte değişmiş" kareler en çok bu kadar (~1,3 megapiksel)
    GROW_NOISE = 1.0        # ekranın geneli bundan çok kıpırdıyorsa (sahne hareketli) katılmaz
    LIVE_MOVE_S = 0.8       # bu kadar süredir aralıksız kıpırdayan kare beliren kutu değildir (sahne): durulması beklenmez
    FRESH_TICKS = 3         # kıpırdaması en çok bu kadar bakış önce bitmiş kare "az önce değişmiş" sayılır
    DRIFT_TICKS = 12        # bu kadar bakıştır kıpırdamayan, okunmayı da beklemeyen karenin "son okunan" görüntüsü tazelenir
    LATE_WINDOW_S = 2.5     # ekranın çoğu birden değişmeye başladıktan sonra bu kadar süre, o sırada eşiğin
    #                         altında kalmış değişiklikler aranır (bkz. _live_mark_changes: "geçişte değişen kare")
    GROW_DIFF = 0.4         # okunacak yere katılacak komşu kare: son okunandan farkı "değişti" eşiğinin bu katını geçen
    LIVE_NOFRAME_S = 0.07   # bu kadar süredir yeni kare gelmediyse ekran durmuştur (daha kısası: oyunun iki karesi arası)
    WAIT_GAP = 0.5          # durulması beklenen yer bu kadar süredir yoklanmadıysa o bekleme bitmiştir (saati sıfırlanır)
    # Beliren yazı durulunca okunur: yazı belirirken (ya da sözcük eklenirken) okunursa yarım okunuyor, çeviri gelip
    # birkaç kez değişiyordu (her seferinde Türkçe sözcük sırası değişip baştan okumak gerekiyordu). Bir bakışta
    # aydınlanma yoksa okunur; en çok screen.settle_max_s beklenir. Kaybolan yazının şeridi beklemeden kalkar.
    # Her şerit, altındaki yazının açık piksellerinin izini (imza) taşır. Her bakışta bu iz yerinde mi diye bakılır:
    # yazı kalkınca ya da yerine başka yazı gelince şerit o an kalkar (okuma ve çeviri beklenmez; önceden yeni
    # altyazının üstünde eski şerit ~1 sn kalıyordu). İz yerindeyse OCR bir kez okuyamadı diye şerit kalkmaz.
    LIVE_SIG_GONE = 0.45    # izin bundan azı yerindeyse yazı gitmiş/değişmiştir
    LIVE_SIG_STAY = 0.7     # bu kadarı yerindeyse yazı duruyor
    LIVE_SIG_NEW = 0.5      # eskide olmayan bu kadar yeni açık piksel (eskininkine oranla): yerine başka yazı gelmiş
    LIVE_SIG_MIN = 12       # iz için en az bu kadar açık piksel (renkli ya da soluk yazının izi yok: eski yol)
    SIG_SHAKY_S = 0.25      # soluk yazının izi: altındaki yer bu kadar süredir aralıksız kıpırdıyorsa ve
    SIG_SHAKY_EXACT = 0.6   #   izin birebir yerinde duran kısmı bundan azsa "yazı yerinde" demeye yetmez (_sig_shaky)
    SIG_SHAKY_EVERY = 1.0   #   izi güvenilmeyen şeridin yeri en çok bu sıklıkla okunup bakılır (_live_sweep)
    VERIFY_MAX_S = 3.0      # şerit yoklaması isteği en çok bu kadar bekler (bkz. _verify_due)
    RECHECK_DEFER_S = 0.7   # "bir kez daha oku", yanında beliren yeni yazıya en çok bu kadar yol verir
    LIVE_SIG_BRIGHT = 200   # izdeki pikseller: altyazı ve açıklama yazısı bundan açık, sahnenin çoğu değil
    # Koyu zemindeki soluk gri yazının (eşya açıklaması, "SPC Buy", "Grenade") izi: çevresindeki karenin
    # ortalamasından belirgin açık pikseller. Önceden bu yazıların izi yoktu: kutu kapanınca ya da başka eşyaya
    # geçince eski şeritler 1-3 sn ekranda kalıyordu. İz karşılaştırılırken 1 adımlık (4 piksel) kayma sayılmaz:
    # imleçle birlikte azıcık kayan açıklama kutusunun şeridi her kaymada kalkıp geri geliyordu.
    LIVE_INK_HI = 40        # izi çıkarırken: ortalamadan bu kadar açık
    LIVE_INK_LO = 25        # izi ararken (biraz soluklaşsa da yerinde sayılsın)
    LIVE_WARM = 8.0         # canlı çeviri açıkken çevirmene bu aralıkla "bağlantıları sıcak tut" denir (sn)
    AWAY_CHECK_S = 0.25     # önde başka program varken bu aralıkla yeniden bakılır (ekran okunmaz)
    AWAY_SOFT_S = 0.5       # ... bu kadar kısa sürerse şeritler kalır (odak bir an başka pencereye geçip dönmüştür)
    AWAY_BACK_S = 0.5       # bekleme bitince izlenen program bu kadar önde kaldıktan sonra okunur (bkz. _live_away)
    TR_THREADS = 5          # çeviri iş parçacıkları (her birinin bağlantısı açık kalır; bir kutuda ~5 yazı olur)

    def _live_reset(self) -> None:
        self._live_gen = getattr(self, "_live_gen", 0) + 1   # beklenen çeviriler artık atılır
        self._live_inflight = set()
        self._live_waiting: list = []
        self._live_superseded: dict = {}   # yerine daha düzgün okunuşu çeviriye giden bekleyenler {anahtar: an}   # çevirisi beklenen yazıların izleri (şeridi gelene dek "duran yazı" sayılır)
        self._live_owed = None          # duran yazının karelerinde görmezden gelinen değişiklik (sonra okunacak)
        self._live_muted = 0            # bu bakışta öyle görmezden gelinen kare sayısı
        self._live_soon_n = 0           # bu bakışta tutma süresi kısaltılan (erken yoklanacak) şerit sayısı
        self._live_holding: set = set()  # şu an tutulan, okunuşu kesin şeritler: {(yazı, kutu)} (bkz. _held_at)
        self._live_holding_wait: list = []   # şu an tutulan, çevirisi beklenen yazılar (bkz. _held_at)
        self._live_tiebreak: dict = {}  # {yazı: an}: önceki okunuşun yerine yalnızca "sonraki" diye geçen okunuşlar
        self._live_ids = itertools.count(1)   # şerit numaraları (bkz. _live_finish: yerine geçilen şeridi bulmak için)
        self._live_quick: dict = {}     # hızlı kip: {şerit numarası: an}; çevrim içi çevirisi beklenen, yan pencereye
        #                                 henüz yazılmamış şeritler (bkz. _live_refined)
        self._live_prev = None          # son karşılaştırılan küçük görüntü
        self._live_prev_white = None    # son karşılaştırılan "yazı pikseli" haritası
        self._live_bright = None        # son karede çok açık pikseller (şeritlerin altındaki yazının izi için)
        self._live_low = None           # son karenin küçük görüntüsünde en koyu kanal (soluk yazının izi için)
        self._live_low_mean = None      # onun karelere göre ortalaması (gerekince hesaplanır)
        self._live_white_now = None     # son karede açık (yazı rengi) pikseller
        self._live_prev_bright = None   # son KARŞILAŞTIRILAN çok açık pikseller (yerinde duran yazının altı dondurulmuş)
        self._live_prev_low = None      # ... ve en koyu kanal
        self._live_held = 0             # bu karede yazısı yerinde durduğu için altı dondurulan şerit sayısı
        self._live_pending = None       # okunmayı bekleyen değişmiş kareler
        self._live_pending_text = None  # bunların içinde yazısı değişmiş olanlar
        self._live_pending_new = None   # bunların içinde yeni beyaz yazı pikseli belirenler (yazı bekleniyor)
        self._live_full = True          # ilk okuma: tüm ekran
        self._live_frame = None
        self._live_frame_t = 0.0        # en son ne zaman yeni kare geldi
        self._live_blocks: list[dict] = []   # ekrandaki şeritler
        self._live_skipped: collections.deque = collections.deque(maxlen=300)   # bilerek çevrilmeyen yazılar
        self._live_ocr_next = 0.0
        self._live_text_next = 0.0      # yazı değişikliği okumaları için ayrı (daha kısa) bekleme
        self._live_heat = None          # karelerin son zamanlarda ne sıklıkla değiştiği (0-1)
        self._live_heat_slow = None     # aynısının uzun vadelisi (~2 sn): sahnenin hep kıpırdayan yerleri
        self._live_empty = None         # kare kare: üst üste kaç kez "yazı belirdi" diye okunup yazı çıkmadı
        self._live_white_heat = None    # karelerde beyaz piksellerin ne sıklıkla değiştiği (parlak sahne: hep)
        self._live_history: collections.deque = collections.deque(maxlen=60)   # son okumalar: (an, şerit, yazılar)
        self._live_hot_next = 0.0
        self._live_hot_last = time.monotonic()   # hep kıpırdayan yerler en son ne zaman okundu
        self._live_hot_passed = False   # sırası geçmiş "kıpırtı" okumasının önüne bir kez durgun yer geçti mi
        self._live_change_frac = 0.0    # son karede ekranın ne kadarı değişti
        self._live_change_cold = 0.0    # durgun (hep kıpırdamayan) yerlerin ne kadarı değişti
        self._live_quiet_until = None   # kare kare: okunup yazı çıkmayan, parlayıp sönen yer ne zamana kadar okunmaz
        self._live_white_slow = None    # kare kare: yazı pikseli değişiminin çok uzun vadeli ortalaması
        self._live_text_seen = None     # kare kare: orada en son ne zaman yazı (şerit) vardı
        self._ocr_raw = 0               # son okumada OCR'ın verdiği satır sayısı (ayıklanmadan önce)
        self._live_last_full = 0.0      # en son tüm ekran ne zaman okundu
        self._live_full_next = 0.0      # durgun yer okuması en erken ne zaman tüm ekran okumasına dönüşebilir
        self._live_text_t = 0.0         # en son ne zaman yazı belirdi/değişti (o sırada daha sık bakılır)
        self._live_recheck: list = []   # [(zaman, kareler)]: yeniden okunacak şeritler
        self._live_shown: list = []     # [(yazı, kutu, zaman)]: az önce gösterilen şeritler (bkz. _grown_from)
        self._live_gone: list = []      # [(yazı, kutu, zaman)]: az önce KALKAN şeritler (bkz. _covered_rest)
        self._live_emitted: set = set()   # ekrana en son gönderilen şeritler (yazı, kutu)
        self._live_holes: dict = {}     # delikli okunan satır parçası → ilk görüldüğü an (bkz. _hole_wait)
        self._live_loud_start = 0.0     # ekranın çoğunun birden değişmeye başladığı an (bkz. _live_mark_changes)
        self._live_was_loud = False
        self._live_read_t = None        # kare kare: en son ne zaman okundu (ya da görüntüsü tazelendi)
        self._live_verify: list = []    # [(istek zamanı, (satır0, satır1, sütun0, sütun1))]: yoklanacak şerit yerleri
        self._live_guard = None         # yerinde duran (tutulan) yazıların kareleri (bkz. _live_mark_changes)
        self._live_yield = None         # bu bakışta yeni yazıya yol veren "bir kez daha oku"nun kareleri
        self._live_yield_t = 0.0        #         ... ve yol vermeye başladığı an (bkz. _recheck_yields)
        self._live_retry_next = 0.0     # okunamayan yeni yazının yeniden denenmesi en erken ne zaman
        self._live_doubt_next = 0.0     # bozuk okunan yeni cümlenin erken yoklanması en erken ne zaman
        self._live_retry_tiles = None   # yeniden denenmek üzere bekleyen kareler
        self._dump_next = 0.0           # tanı kaydı en erken ne zaman
        self._live_rise = None          # son karede yazı beliren / aydınlanan kareler (durulma denetimi)
        self._live_ref = None           # karelerin son okunduğu andaki küçük görüntüsü (değişiklik buna göre ölçülür)
        self._live_act = None           # kare kare: bu bakışta bir öncekine göre ortalama fark
        self._live_noise = 0.0          # bunun ortancası: ekranın geneli ne kadar kıpırdıyor
        self._live_still = None         # kare kare: üst üste kaç bakıştır kıpırdamıyor
        self._live_differs = None       # kare kare: son okunandan farklı mı
        self._live_differs_low = None   # aynısının düşük eşiklisi (seyrek, ince yazı: okunacak yere katılacak komşular)
        self._live_busy = None          # kare kare: bu bakışta kıpırdıyor mu (düşük eşik)
        self._live_busy_slow = None     # bunun uzun vadeli sıklığı (0-1): hep kıpırdayan yer
        self._live_busy_since = None    # kare kare: aralıksız kıpırdama ne zaman başladı (0: kıpırdamıyor)
        self._live_perp = None          # kare kare: hep kıpırdayan sahne parçası mı (beliren kutu/yazı değil)
        self._live_forced = False       # son seçilen yer durulmadan (bekleme süresi dolduğu için) mi okunuyor
        self._live_wait_calm = False    # durulmayı bekleten şey durgun yerde açılan/kayan kutu mu
        self._live_wait_t = 0.0         # (tüm ekran okuması) durulmasını beklemeye ne zaman başlandı (0: beklenmiyor)
        self._live_wait_seen = 0.0      # ... en son ne zaman yoklandı
        self._live_wait_since = None    # kare kare: o karenin öbeği durulmayı ne zamandır bekliyor (0: beklemiyor)
        self._live_wait_tick = None     # kare kare: en son ne zaman yoklandı
        self._live_recheck_t = 0.0      # yeniden okuma durulmayı ne zamandır bekliyor (0: beklemiyor)
        self._live_soon = False         # beklerken bir sonraki bakış hemen gelsin
        self._live_gate_t = 0.0
        self._live_minor_next = 0.0     # tek tük kareler en erken ne zaman okunur
        self._live_black = False
        self._live_gdi_warned = False
        self._grab_ema = 0.0            # ekran yakalamanın ortalama süresi (uzarsa daha seyrek bakılır)
        self._grab_last = 0.0           # son yakalamanın süresi (tanı kaydı için)
        self._grab_slow = False         # yakalama "yavaş" durumda mı (günlüğe geçişleri yazmak için)
        self._grab_note_t = 0.0
        if not hasattr(self, "_totals"):
            self._totals = collections.Counter()   # açılıştan beri (performans raporu)
        self._totals.update(getattr(self, "_stats", None) or {})   # yarım kalan dönem de sayılsın
        self._stats = collections.Counter()   # tanı: son 30 sn'de ne kadar iş yapıldı (günlüğe yazılır)
        self._gloss = None                    # oyun sözlüğü (ilk çeviride kurulur; bkz. _game_terms)
        self._names_state = None              # yeni sözlüğe bulunan adlar yeniden verilsin (bkz. _game_terms)
        self._stats_t = time.monotonic()

    GRAB_SLOW_S = 0.025        # yakalama ortalaması bunu geçince "yavaş" sayılır

    def _slow_grab_interval(self, interval: float) -> float:
        """Ekran görüntüsü almak yavaşken (ekran kartı meşgul) bakış aralığı.

        Önceden aralık, yakalama süresinin 10 katına (en çok 0,5 sn) çıkıyordu ("oyuna yer açmak için daha
        seyrek bak"). Yakalama ~80 ms sürünce program saniyede yalnızca 2 kez bakıyor, yeni yazı geç çevriliyor, eski
        şeritler yeni yazının üstünde kalıyordu; seyrek bakmak oyunun FPS'ini de artırmıyordu. Yakalamanın uzun sürmesi
        çoğunlukla ekran kartının sırasını beklemektir. Şimdi: yakalama süresinin 2 katı kadar ara (program zamanının en
        çok yarısını yakalamada geçirsin), en çok screen.live_slow_interval_s (0,2 sn). Durulma beklerken ve "az önce
        okundu" kapısında bu sınır uygulanmaz (çağıran, sonradan kısaltır)."""
        if self._grab_ema <= self.GRAB_SLOW_S:
            return interval
        try:
            limit = float(self.cfg.get("screen.live_slow_interval_s") or 0.2)
        except (TypeError, ValueError):
            limit = 0.2
        return max(interval, min(limit, self._grab_ema * 2))

    def _note_grab_speed(self, now: float) -> None:
        """Yakalama süresi belirgin değişince günlüğe bir satır (oyunun görüntü yolu değişince olur; FPS düşüşünün
        ne zaman başlayıp bittiğini günlükten izlemek için). En çok 5 saniyede bir."""
        slow = self._grab_ema > 0.04 if not self._grab_slow else self._grab_ema > 0.02
        if slow == self._grab_slow or now - self._grab_note_t < 5.0:
            return
        self._grab_slow, self._grab_note_t = slow, now
        log.info("Ekran yakalama %s: ortalama %d ms", "yavaşladı" if slow else "hızlandı", int(self._grab_ema * 1000))

    def _live_tick(self) -> None:
        started = time.monotonic()
        rect = self.live_rect
        self._live_gate_t = 0.0   # bu bakışta okunacak yer vardı ama "az önce okundu" beklemesine takıldıysa: ne zamana
        self._live_why = ""
        rec = self._rec_sync() if (self._rec is not None or self.cfg.get("screen.debug_dump")) else None
        if rec is not None:
            rec.tick(started)
        interval = 0.0
        try:
            # DXGI'da yeni kare yoksa ekran değişmemiştir (oyunlar her karede yeni kare verir)
            self._stats["bakış"] += 1
            # Süreler time.perf_counter ile ölçülür: time.monotonic Windows'ta (Python 3.12 ve öncesi) 15,6
            # ms'lik adımlarla ilerliyor, 16 ms süren WGC bakışı günlükte 0, 15 ya da 31 ms görünüyordu.
            t_grab, c_grab = time.perf_counter(), time.thread_time()
            arr = self.grabber.grab_array(*rect, fresh_only=self._live_frame is not None)
            took_grab = time.perf_counter() - t_grab
            self._grab_ema = 0.8 * self._grab_ema + 0.2 * took_grab
            self._grab_last = took_grab
            self._stats["yakalama ms"] += int(took_grab * 1000)
            # (işlemci süresi: yakalama uzun sürerken iş mi yapılıyor, ekran kartı mı bekleniyor, günlükten anlaşılsın)
            self._stats["yakalama işlemci ms"] += int((time.thread_time() - c_grab) * 1000)
            self._stats["en uzun yakalama ms"] = max(self._stats["en uzun yakalama ms"], int(took_grab * 1000))
            self._note_grab_speed(started)
            if arr is not None:
                self._stats["kare"] += 1
                if is_black_array(arr):
                    if not self._live_black:
                        self._live_black = True
                        self.on_status("Canlı çeviri: ekran görüntüsü simsiyah geliyor — oyunu 'Pencereli tam "
                                       "ekran' yapın", "warn")
                        self._live_blocks = []
                        self._live_emit(rect, [], [])
                    self._live_why = "siyah kare"
                    return
                if self._live_black:
                    self._live_black = False
                    self._live_full = True
                self._live_frame = arr
                self._live_frame_t = started
                self._live_mark_changes(arr)
                self._live_sweep(rect)
            elif self._live_frame is None:
                self._live_why = "kare yok"
                return
            else:
                self._live_why = "yeni kare yok; "
                self._live_change_frac = self._live_change_cold = 0.0   # yeni kare yok: ekran durgun
                if started - self._live_frame_t >= self.LIVE_NOFRAME_S:
                    self._live_rise = None
                # (Daha kısa süredir kare gelmediyse oyun yalnızca iki karesinin arasındadır: saniyede 20-30 kare
                # veren oyunda beliren kutu "durdu" sanılıp yarım okunmasın; son karenin durumu geçerli kalır.)
            pending = self._live_pending
            if pending is None:
                self._live_why += "hazır değil"
                return
            quiet = self._live_quiet(started)
            if quiet is not None and quiet.any():
                # Az önce okunup yazı çıkmayan yer (kıpırdayan karakter, kılıcın ışığı, fener) bir süre okuma
                # BAŞLATAMAZ. Beklemesi silinmez: sessizliği bitince, hâlâ değişmiş duruyorsa okunur; komşusu okunurken
                # de bölgenin içinde kalır. Beklemesi silinirse sessizken orada açılan kutu,
                # sessizlik bittikten sonra da (yeniden değişmedikçe) okunmaz.
                pending = (pending & ~quiet) | self._live_row_tail(pending, quiet)
            due = [m for t, m in self._live_recheck if t <= started]
            forced = self._verify_due(started, pending) if self._live_verify else None
            self._live_yield = None
            if not due and forced is None:
                self._live_yield_t = 0.0
            if (due or forced is not None) and started >= self._live_text_next:
                self._live_recheck = [(t, m) for t, m in self._live_recheck if t > started]
                mask = np.zeros_like(pending)
                verify = False
                for m in due:
                    if m.shape == pending.shape:
                        mask |= m
                retry = self._live_retry_tiles
                retry = retry & mask if retry is not None and retry.shape == mask.shape else None
                if quiet is not None and quiet.shape == mask.shape:
                    mask &= ~quiet if retry is None else ~(quiet & ~retry)   # yeniden deneme sessizliği aşar
                # O arada yeniden değişmiş (okunmayı bekleyen) yer olağan yoldan, durulunca ve tamamıyla okunur:
                # önceden kapanan kutunun yerinin "yeniden denenmesi", aynı yerde beliren yeni kutunun yalnızca
                # başlığını okuyup asıl okumayı 0,15-0,3 sn geciktiriyordu. Hep kıpırdayan sahnenin üstündeki yazı
                # (altyazı) hariç: orası hep "bekliyor" görünür, yeniden okuma orada gerekli.
                again = pending.copy()
                if self._live_perp is not None and self._live_perp.shape == again.shape:
                    again &= ~self._live_perp
                if again.shape == mask.shape and (mask & again).any():
                    self._stats["yeniden okuma devri"] += 1
                    mask &= ~again
                    if retry is not None:
                        self._live_retry_tiles &= ~again
                        retry = retry & mask
                if forced is not None and forced.shape == mask.shape:
                    # Şerit yoklaması: susturulmuş ya da yeniden değişmiş (ama olağan yolun okumadığı) yerde
                    # de yapılır. Önceden hep kıpırdayan karakterin üstüne konan şeridin "bir kez daha oku"su düşüyor,
                    # yazısı çoktan gitmiş şerit bir sonraki rastgele okumaya dek (20 sn) kalıyordu.
                    verify = bool((forced & ~mask).any())      # (yalnızca yoklama için okunacak kare var)
                    mask |= forced
                if mask.any() and self._recheck_yields(mask, pending, started):
                    # Hemen yanında yeni yazı okunmayı bekliyor: önce o (ve onunla birlikte burası)
                    self._live_recheck.append((started, mask))
                    self._live_yield = mask
                    self._live_why += "yeniden: yazıya yol verdi; "
                elif mask.any():
                    limit = float(self.cfg.get("screen.settle_max_s", 0.2) or 0.0)
                    first = self._live_recheck_t or started
                    if not self._live_settled(mask) and started - first < limit - 0.005 \
                            and self.grabber.last_backend != "GDI":
                        # Yazı hâlâ beliriyor: biraz sonra. Bu sırada yeni beliren yazı bekletilmez (aşağıdaki
                        # yollar çalışır): önceden yanıp sönen bir yerin yeniden okunması beklenirken açılan kutu
                        # da bekliyordu.
                        self._live_recheck_t = first
                        self._live_recheck.append((started, mask))
                        self._live_soon = True
                        self._live_why += "yeniden: duruluyor; "
                    else:
                        self._live_recheck_t = 0.0
                        self._live_yield_t = 0.0
                        if retry is not None:
                            self._live_retry_tiles &= ~mask
                        extra = {"retry_tiles": retry} if retry is not None and retry.any() else {}
                        if verify:
                            self._stats["şerit yoklaması"] += 1      # (yapılan okuma sayılır, bekleyiş değil)
                        self._live_read(rect, self._live_frame, mask, recheck=True,
                                        why="deneme" if extra else "yeniden", **extra)
                        return
            if not pending.any():
                self._live_wait_t = 0.0
                self._live_why += "bekleyen yok"
                return   # ekran değişmedi: şeritler olduğu gibi kalır, okuma yapılmaz
            if self._live_full:   # ilk bakış: tüm ekran
                if started >= self._live_ocr_next:
                    self._live_read(rect, self._live_frame, np.ones_like(pending), why="ilk")
                else:
                    self._live_why += "ilk: kapı"
                return
            text = pending & self._live_pending_text
            wheat = self._live_white_heat
            if wheat is not None and wheat.shape == text.shape:
                # Sürekli parlayıp sönen sahne parçası (ateş, ışıltı) yazı sayılmaz. Yalnızca hep kıpırdayan yerde:
                # yavaşça kayarak beliren kutunun başlığı da birkaç bakış üst üste "beyaz piksel değişti" verir;
                # önceden o yüzden elenip kutunun yalnızca alt köşesi (düğmeler ve son satır: "over 10s.") okunuyordu.
                flicker = wheat > 0.5
                if self._live_perp is not None and self._live_perp.shape == text.shape:
                    flicker &= self._live_perp
                text &= ~flicker
            heat = self._live_heat
            hot = heat > 0.45 if heat is not None and heat.shape == pending.shape else np.zeros_like(pending)
            still, perp = self._live_still, self._live_perp
            if still is not None and perp is not None and still.shape == pending.shape \
                    and perp.shape == pending.shape:
                # Belirmesi bitmiş kutu (birkaç bakış üst üste değişti, şimdi durdu) "hep kıpırdıyor" sayılmaz:
                # önceden üç bakışta öyle sayılıp saniyede bir okunan yola düşüyordu.
                hot = hot & ~((still >= 1) & ~perp)
            barren = self._barren()
            if barren is not None and barren.shape == hot.shape:
                # İki kez üst üste yazısız okunmuş yer sahnedir (ara ara kıpırdayan karakter): durdukça parça parça
                # değil, kıpırdayan yerlerle birlikte, seyrek ve topluca yoklanır.
                hot = hot | barren
            # Hep kıpırdayan yerin ("kıpırtı") seyrek okuması sıra bulamadıysa (kenarındaki kareler durmadan "yazı
            # değişti" ya da "durgun yer değişti" sayılıp her bakışı kendine ayırıyorsa) durgun yerden önce okunur.
            # Yalnızca GERÇEKTEN okunacaksa. Örnek (satıcı ekranı): sıra "kıpırtı"ya geçmiş sayılıp yazı
            # ve durgun yer yolları kapatılıyor, kıpırtı yolu da "yeni kıpırdamaya başlamış yer durulsun" diye
            # okumuyordu; soldaki karakter kıpırdadıkça hiçbir şey okunmuyor, açılan kutu 2-4 sn çevrilmeden
            # kalıyordu. Yazı her zaman önce gelir.
            slow = self._live_heat_slow
            hot_due = started >= self._live_hot_next and bool((pending & hot).any())
            hot_wait = False
            if hot_due and slow is not None and slow.shape == hot.shape:
                fresh = pending & hot & (slow <= self.LIVE_CALM)
                # Kıpırdamaya yeni başlamış ve hâlâ aydınlanan yer: yavaşça beliren kutudur (üç karede "hep
                # kıpırdıyor" sayılır). Durulmadan okunmaz: yarım okunup yanlış çevriliyordu.
                hot_wait = bool(fresh.any()) and not self._live_settled(fresh)
            starved = hot_due and not hot_wait and started - self._live_hot_last > 2.5 * self.LIVE_HOT_GAP
            held = None
            if text.any() and started < self._live_text_next and float(text.mean()) <= 0.4:
                # Yazı değişti ama az önce bir okuma yapıldı: bekleme biter bitmez bakılır. Önceden bir sonraki
                # bakış olağan aralıkla (0,1-0,2 sn sonra) geliyor, açılan kutu o kadar geç okunuyordu.
                self._live_text_t = started
                self._live_gate_t = self._live_text_next
                self._live_why += "yazı: kapı; "
            if text.any() and started >= self._live_text_next and float(text.mean()) <= 0.4:
                # Yazı belirdi, değişti ya da kalktı (altyazı, açılan kutu): yalnızca orası okunur. Beliriyorsa
                # (bu karede hâlâ aydınlanıyorsa) bir bakış sonra okunur; kalktıysa hemen (şerit hemen kalksın).
                target, waiting, minor = self._live_pick(self._live_grow(text), started)
                if target is not None or waiting:
                    self._live_text_t = started
                if target is not None:
                    # (Yazı beklentisi yalnızca yeni beyaz pikselin belirdiği karelerdedir, bkz. _live_read: önceden
                    # kapanan kutunun boş kalan yeri de "yazı bekleniyor" diye iki kez okunuyordu.)
                    also = self._live_yield
                    if also is not None and also.shape == target.shape and not minor \
                            and (_dilate(also) & target).any():
                        # Yol veren "bir kez daha oku"nun yeri bu okumaya katılır: iki okuma yerine bir
                        target = target | also
                        self._live_read(rect, self._live_frame, target, why="yazı", minor=minor,
                                        settled=self._settled_read(target), flux=self._live_forced, also=also)
                        return
                    self._live_read(rect, self._live_frame, target, why="yazı", minor=minor,
                                    settled=self._settled_read(target), flux=self._live_forced)
                    return
                if waiting:
                    self._live_why += "yazı: duruluyor"
                    return                        # hâlâ beliriyor: az sonra
                held = text                       # tek tük kareler sırasını bekliyor: öteki yollar çalışır
                self._live_why += "yazı: tek tük; "
            if started < self._live_ocr_next:
                if (pending & ~hot).any():
                    gate = self._live_ocr_next
                    self._live_gate_t = min(self._live_gate_t, gate) if self._live_gate_t else gate
                self._live_why += "kapı"
                return   # az önce okundu: oyuna işlemci kalsın (değişiklikler birikip sonra okunur)
            cold = pending & ~hot
            if held is not None:
                cold &= ~held
            moving = float(hot.mean())
            if float(pending.mean()) > 0.4 and (float(cold.mean()) > 0.4 or moving > 0.6):
                # Görüntünün çoğu değişti (menü açıldı, kamera dönüyor): tüm ekran okunur. Kamera dönerken okumak
                # işe yaramaz ve oyunu yorar; ekran durulunca (ya da en geç 4 sn'de bir) okunur. Yalnızca bir yeri
                # hep kıpırdayan ekranda (satıcı ekranında soldaki karakter) durgun yerlere bakılır: önceden bu
                # yüzden eşya kutuları ancak 4 sn'de bir tüm ekran okumasıyla, 1-2 sn gecikmeyle çevriliyordu.
                calm = (self._live_change_frac if moving > 0.6 else self._live_change_cold) < 0.1
                if started >= self._live_full_next and (calm or started - self._live_last_full >= 4.0):
                    if not self._live_settled(cold) and self._live_wait(started):
                        self._live_why += "tüm: duruluyor"
                        return                    # açılan menü/kutu hâlâ beliriyor: yarım okunmasın
                    self._live_hot_last = started
                    self._live_read(rect, self._live_frame, np.ones_like(pending), why="tüm")
                else:
                    self._live_why += "tüm: sırası gelmedi" if calm else "tüm: ekran dönüyor"
                return
            if cold.any():
                # durgun yerdeki değişiklik (yalnızca o bölge okunur; tüm ekranı gerektiriyorsa sırasını bekler);
                # açılan kutu/yazı hâlâ beliriyorsa az sonra. Sırası geçmiş "kıpırtı" okuması yalnızca tek tük
                # karelerin (ışıltı, sayaç) önüne geçer; durulmuş bir kutu her zaman önce okunur.
                target, _waiting, minor = self._live_pick(self._live_grow(cold), started)
                if target is not None and not (starved and (minor or self._live_hot_passed)):
                    self._live_hot_passed = starved    # (sırası geçmiş "kıpırtı"nın önüne üst üste iki kez geçilmez)
                    self._live_read(rect, self._live_frame, target, why="durgun", gentle=True, minor=minor,
                                    settled=self._settled_read(target), flux=self._live_forced)
                    return
                self._live_why += ("durgun: sıra kıpırtıda; " if target is not None
                                   else "durgun: duruluyor; " if _waiting else "durgun: seçilmedi; ")
            if hot_wait:
                self._live_soon = True
                self._live_why += "kıpırtı: duruluyor"
            elif hot_due:
                rest = pending if held is None else pending & ~held    # (sırasını bekleyen tek tük kareler hariç)
                if (rest & hot).any():
                    self._live_hot_next = started + self.LIVE_HOT_GAP
                    self._live_hot_last = started
                    self._live_hot_passed = False
                    # (yalnızca kıpırdayan kareler: durgun yerde bekleyenler kendi yollarından, küçük bölgeyle okunur)
                    self._live_read(rect, self._live_frame, rest & hot, hot=True, why="kıpırtı")   # seyrek
        finally:
            # Yazı hareketliyken (son 8 sn'de yazı değiştiyse: diyalog, menüde gezinme) saniyede ~10, değilse ~5 kez
            # bakılır (oyunu boşuna yormasın). Önceden 3 sn'ydi: diyalogda satır arası 3 sn'yi geçince yeni altyazı
            # 0,2 sn'ye kadar geç fark ediliyordu.
            busy = time.monotonic() - self._live_text_t < 8.0
            interval = float(self.cfg.get("screen.live_fast_interval_s" if busy else "screen.live_interval_s")
                             or (0.1 if busy else 0.2))
            interval = self._slow_grab_interval(interval)
            if self._live_soon:   # beliren yazının durulması bekleniyor: bir sonraki bakış hemen gelsin
                self._live_soon = False
                interval = min(interval, float(self.cfg.get("screen.live_wait_interval_s") or 0.05))
            if self._live_gate_t:
                interval = min(interval, max(0.03, self._live_gate_t - started))
            if self.grabber.last_backend == "GDI":
                # Hızlı yakalama (DXGI) yok: eski yol (GDI) her bakışta oyunu yavaşlatır, seyrek bakılır
                interval = max(interval, 1.0)
                if not self._live_gdi_warned:
                    self._live_gdi_warned = True
                    log.warning("Canlı çeviri GDI ile yakalıyor (DXGI yok): saniyede bir bakılacak")
                    self.on_status("Canlı çeviri yavaş modda: hızlı ekran yakalama (DXGI) açılamadı, saniyede bir "
                                   "bakılıyor. oyun_cevirmeni.log dosyasını gönderin.", "warn")
            self._live_next = max(started + interval, time.monotonic() + 0.02)
            if rec is not None:
                self._rec_state(rec, started, interval)
            self._live_keep_warm(started)
            if self._live_quick:
                self._live_quick_sweep(rect, time.monotonic())
            self._log_stats()

    # --- şeridin altındaki yazının izi (imza) --------------------------------------------------
    def _sig_box(self, rect, r) -> tuple[int, int, int, int]:
        """Ekran dikdörtgeninin karşılaştırma görüntüsündeki (her 4. piksel) yeri: (satır0, satır1, sütun0, sütun1)."""
        s = self.LIVE_STEP
        x, y, w, h = r
        return (max(0, int(y - rect[1]) // s), max(0, int(y + h - rect[1]) // s + 1),
                max(0, int(x - rect[0]) // s), max(0, int(x + w - rect[0]) // s + 1))

    def _ink_box(self, r0: int, r1: int, c0: int, c1: int, add: float) -> np.ndarray | None:
        """Karşılaştırma görüntüsünün bir parçasında, bulunduğu karenin ortalamasından add kadar açık pikseller."""
        low = self._live_low
        if low is None:
            return None
        k = max(1, self.LIVE_TILE // self.LIVE_STEP)
        mean = self._live_low_mean
        if mean is None:
            th, tw = low.shape
            ny, nx = -(-th // k), -(-tw // k)
            padded = np.pad(low, ((0, ny * k - th), (0, nx * k - tw)), mode="edge")
            mean = padded.reshape(ny, k, nx, k).mean(axis=(1, 3), dtype=np.float32)
            self._live_low_mean = mean
        sub = low[r0:r1, c0:c1]
        if sub.size == 0:
            return None
        rows = np.minimum(np.arange(r0, r0 + sub.shape[0]) // k, mean.shape[0] - 1)
        cols = np.minimum(np.arange(c0, c0 + sub.shape[1]) // k, mean.shape[1] - 1)
        return sub > mean[np.ix_(rows, cols)] + add

    def _signature(self, rect, r):
        """Yazının bu karedeki açık pikselleri (şerit kalkmalı mı diye sonra bununla bakılır); yoksa None.
        Çok açık (beyaz) yazının izi "b"; koyu zemindeki soluk yazınınki (çevresinden açık pikseller) "i"."""
        white = self._live_bright
        if white is None:
            return None
        r0, r1, c0, c1 = self._sig_box(rect, r)
        ref = white[r0:r1, c0:c1]
        bright = int(ref.sum())
        ink = self._ink_box(r0, r1, c0, c1, self.LIVE_INK_HI)
        inks = int(ink.sum()) if ink is not None and ink.shape == ref.shape else 0
        if bright >= self.LIVE_SIG_MIN and bright * 2 >= inks:
            return (r0, r1, c0, c1, ref.copy(), "b")          # beyaz yazı (altyazı)
        if inks >= self.LIVE_SIG_MIN:
            on = self._ink_box(r0, r1, c0, c1, self.LIVE_INK_LO)
            if on is not None and float(on.mean()) <= 0.45:   # (zemin çok karışıksa iz güvenilmez)
                return (r0, r1, c0, c1, ink, "i")             # soluk yazı (yalnızca kalın sayıları beyaz)
        if bright >= self.LIVE_SIG_MIN:
            return (r0, r1, c0, c1, ref.copy(), "b")
        return None

    @staticmethod
    def _sig_kind(sig) -> str:
        """İzin türü: "b" beyaz yazı (altyazı; kayma payı yok, yerine başka yazı gelince hemen anlaşılır), "i" koyu
        zemindeki soluk yazı (açıklama kutusu; imleçle azıcık kayabilir, 1 adımlık kayma sayılmaz)."""
        return sig[5] if len(sig) > 5 else "b"

    def _sig_now(self, sig, strict: bool) -> np.ndarray | None:
        """İzin yerindeki şimdiki pikseller: strict ise izi çıkarırkenki eşikle, değilse biraz gevşek."""
        r0, r1, c0, c1, ref = sig[:5]
        if self._sig_kind(sig) == "i":
            cur = self._ink_box(r0, r1, c0, c1, self.LIVE_INK_HI if strict else self.LIVE_INK_LO)
        else:
            white = self._live_bright if strict else (self._live_white_now if self._live_white_now is not None
                                                       else self._live_bright)
            cur = None if white is None else white[r0:r1, c0:c1]
        if cur is None or cur.shape != ref.shape:
            return None
        return cur

    def _sig_ratio(self, b: dict) -> float | None:
        """Şeridin altındaki yazının açık piksellerinin ne kadarı hâlâ yerinde (0-1); iz yoksa None."""
        sig = b.get("sig")
        if sig is None:
            return None
        cur = self._sig_now(sig, strict=False)
        ref = sig[4]
        base = int(ref.sum())
        if cur is None or not base:
            return None
        if self._sig_kind(sig) == "i":
            cur = _dilate(cur)       # imleçle 2-4 piksel kayan açıklama kutusu: yazı yerinde sayılır
        return float(np.count_nonzero(ref & cur)) / base

    def _sig_shaky(self, b: dict, now: float) -> bool:
        """Soluk yazının izi ("i": çevresinden açık pikseller) şu an "yazı yerinde" demeye yetmez mi?

        O iz koyu, durgun bir kutunun üstünde çıkarılır ve bir piksel kayma payıyla aranır. Kutu kapanıp yerinde
        dokulu ve kıpırdayan bir sahne (karakterin gövdesi) kalınca, rastgele "çevresinden açık" pikseller o payla
        izin çoğunu tutturur: yazı çoktan gitmişken "yerinde" çıkar. Örnek: kapanan miktar
        kutusunun "SPC BUY" yazısı satıcının gövdesinin üstünde okundu; kutu gitti, şerit 20 sn asılı kaldı (araya
        giren okuma "izi yerinde, OCR okuyamadı" deyip bıraktı).

        Yazı gerçekten duruyorsa pikselleri BİREBİR yerindedir ve altındaki yer aralıksız kıpırdamaz; ikisi de
        tutmuyorsa iz kanıt sayılmaz (şerit "izi olmayan yazı" gibi ele alınır: iki kez okunamayınca kalkar)."""
        sig = b.get("sig")
        if sig is None or self._sig_kind(sig) != "i":
            return False
        since = self._live_busy_since
        if since is None:
            return False
        k = max(1, self.LIVE_TILE // self.LIVE_STEP)
        r0, r1, c0, c1 = sig[:4]
        box = since[r0 // k:max(r0 // k + 1, -(-r1 // k)), c0 // k:max(c0 // k + 1, -(-c1 // k))]
        if box.size == 0 or float(((box > 0.0) & (now - box >= self.SIG_SHAKY_S)).mean()) < 0.5:
            return False                  # altındaki yer (çoğunlukla) durgun: iz güvenilir
        delta = self._sig_delta(b)
        if delta is None:
            return False
        base, lost_px, _new_px = delta
        return 1.0 - float(np.count_nonzero(lost_px)) / base < self.SIG_SHAKY_EXACT

    def _recheck_yields(self, mask: np.ndarray, pending: np.ndarray, started: float) -> bool:
        """Sırası gelen "bir kez daha oku", hemen yanında okunmayı bekleyen yeni yazıya yol versin mi?

        Örnek (satıcı ekranında eşyalar arasında hızlı gezinme): yeni eşyanın kutusu belirirken,
        öncekinin şeritleri için sırada bekleyen "bir kez daha oku" asıl okumanın ÖNÜNE geçti. O okuma yeni
        kutunun yalnızca açıklamasını okudu (306 ms), başlık ve düğmeler ancak ondan sonraki asıl okumayla (260 ms)
        geldi: 0,4 sn gecikme. 7 dakikada 14 kez (ortalama 169 ms, en çok 359 ms), çoğu eşya kutularında.

        Yazı yolunun bu bakışta ele alacağı, yazıya benzeyen (en az üç kare) bir öbek bu yere değiyorsa önce o
        okunur; yoklamanın yeri de aynı okumaya katılır (bkz. _live_tick). O öbek belirmeyi sürdürüyorsa yoklama da
        bekler (yarım belirmiş kutuyu okumasın). En çok RECHECK_DEFER_S: yazı yolu okuyamıyorsa eski sıra.

        Yoklanacak yer, yerinde duran (tutulan) bir yazının karelerine değiyorsa kural işlemez: o yazı asıl okumaya
        katılıp baştan sona yeniden okunmasın (bkz. _live_hold; altyazının yanında gezen parıltı)."""
        limit = self.RECHECK_DEFER_S
        ptext = self._live_pending_text
        if limit <= 0 or ptext is None or ptext.shape != mask.shape or started < self._live_text_next:
            return False
        guard = self._live_guard
        if guard is not None and guard.shape == mask.shape and (guard & mask).any():
            return False
        if self._live_yield_t and started - self._live_yield_t > limit:
            return False
        text = pending & ptext
        wheat, perp = self._live_white_heat, self._live_perp
        if wheat is not None and wheat.shape == text.shape:
            flicker = wheat > 0.5
            if perp is not None and perp.shape == text.shape:
                flicker &= perp
            text &= ~flicker                      # (yazı yolundaki kuralın aynısı: parlayıp sönen sahne yazı değil)
        if not text.any() or float(text.mean()) > 0.4:
            return False
        big, _small = self._live_split(self._live_grow(text))
        if not (_dilate(mask) & big).any():
            return False
        if not self._live_yield_t:
            self._live_yield_t = started
        return True

    def _verify_request(self, rect, strip_rect) -> None:
        """Şeridin yeri az sonra bir kez daha okunsun: orası susturulmuş ya da yeniden değişmiş olsa da
        (bkz. _verify_due). Yeni konan şeridin olağan "bir kez daha oku"su bu iki durumda düşüyordu."""
        self._live_verify.append((time.monotonic(), self._tile_box(rect, strip_rect)))
        if len(self._live_verify) > 64:
            del self._live_verify[:-64]

    def _verify_due(self, now: float, pending: np.ndarray) -> np.ndarray | None:
        """Sırası gelmiş şerit yoklamalarının kareleri (yoksa None).

        İstek, o yer bir kez okunana dek durur (en çok VERIFY_MAX_S): araya giren herhangi bir okuma orayı bütünüyle
        kapsadıysa yoklama yapılmış sayılır. Orası o arada yeniden değişmişse (yeni kutu beliriyor) önce olağan yola
        bırakılır: yarım belirmiş kutunun yalnızca bir parçası okunmasın (bkz. _live_tick, "yeniden okuma devri").
        Olağan yol orayı okumadıysa (hep kıpırdayan yer okunmayı bekletir) LIVE_RECHECK kadar daha beklenip yoklanır."""
        rt, perp = self._live_read_t, self._live_perp
        if rt is None or rt.shape != pending.shape:
            self._live_verify = []
            return None
        ny, nx = pending.shape
        keep, mask = [], None
        for t, (r0, r1, c0, c1) in self._live_verify:
            if now - t > self.VERIFY_MAX_S or r0 >= ny or c0 >= nx:
                continue
            box = (slice(r0, min(r1, ny - 1) + 1), slice(c0, min(c1, nx - 1) + 1))
            if float(rt[box].min()) > t:
                continue                  # o yer o arada okundu
            keep.append((t, (r0, r1, c0, c1)))
            if now - t < self.LIVE_RECHECK:
                continue
            changed = pending[box]
            if perp is not None and perp.shape == pending.shape:
                changed = changed & ~perp[box]
            if changed.any() and now - t < 2.0 * self.LIVE_RECHECK:
                continue                  # yeniden değişmiş: önce olağan yol okusun
            if mask is None:
                mask = np.zeros_like(pending)
            mask[box] = True
        self._live_verify = keep
        return mask

    def _sig_new(self, b: dict) -> float | None:
        """Şeridin altında, eski yazıda olmayan yeni çok açık piksellerin eski yazınınkine oranı: aynı yere başka bir
        yazı geldi mi (ör. "I don't have any more questions." yerine "I should get moving.")?"""
        sig = b.get("sig")
        if sig is None:
            return None
        cur = self._sig_now(sig, strict=True)
        ref = sig[4]
        base = int(ref.sum())
        if cur is None or not base:
            return None
        if self._sig_kind(sig) == "i":
            ref = _dilate(ref)
        return float(np.count_nonzero(cur & ~ref)) / base

    def _sig_gone(self, b: dict) -> bool:
        """Şeridin altındaki yazı kalktı ya da yerine başka yazı geldi mi (izine göre; iz yoksa False)?"""
        ratio = self._sig_ratio(b)
        if ratio is None:
            return False
        if ratio < self.LIVE_SIG_GONE:
            return True
        new = self._sig_new(b)
        return new is not None and new > self.LIVE_SIG_NEW and ratio < self.LIVE_SIG_STAY

    def _live_sweep(self, rect) -> None:
        """Yazısı kalkan ya da değişen şeridi o an kaldırır (okuma ve çeviri beklenmez): yeni altyazı eskisinin
        şeridinin altında kalmaz, kapanan diyalog seçeneklerinin şeridi boşlukta asılı durmaz."""
        if not self._live_blocks or self._live_full:
            return
        self._live_note_text(rect, [b["rect"] for b in self._live_blocks])   # (kalkmadan önce: yeri akılda kalsın)
        kept = []
        now = time.monotonic()
        for b in self._live_blocks:
            if self._sig_gone(b):
                continue
            if now - b.get("shaky_t", 0.0) >= self.SIG_SHAKY_EVERY and self._sig_shaky(b, now):
                # İz "yerinde" diyor ama güvenilmez (bkz. _sig_shaky): şerit kendiliğinden kaldırılmaz
                # (yazı gerçekten duruyor olabilir), yeri az sonra okunup bakılır.
                b["shaky_t"] = now
                self._verify_request(rect, b["rect"])
                self._stats["güvenilmeyen iz"] += 1
            kept.append(b)
        if len(kept) != len(self._live_blocks):
            self._stats["anında kalkan"] += len(self._live_blocks) - len(kept)
            self._live_blocks = kept
            self._live_emit(rect, kept, [])

    def _live_note_text(self, rect, rects) -> None:
        """Yazı (şerit) bulunan kareleri "az önce burada yazı vardı" diye işaretler (bkz. _live_account)."""
        pending = self._live_pending
        if pending is None:
            return
        seen = self._live_text_seen
        if seen is None or seen.shape != pending.shape:
            seen = self._live_text_seen = np.zeros(pending.shape, np.float64)
        tile, (ny, nx), now = self.LIVE_TILE, pending.shape, time.monotonic()
        pad = tile // 2
        for x, y, w, h in rects:
            c0, c1 = max(0, int((x - rect[0] - pad) // tile)), min(nx - 1, int((x + w - rect[0] + pad) // tile))
            r0, r1 = max(0, int((y - rect[1] - pad) // tile)), min(ny - 1, int((y + h - rect[1] + pad) // tile))
            if r1 >= r0 and c1 >= c0:
                seen[r0:r1 + 1, c0:c1 + 1] = now

    def _live_away(self, now: float) -> bool:
        """Önde başka bir programın penceresi mi var (izlenen program, yani oyun, önde değil)? Öyleyse bu bakış
        yapılmaz: o programın yazıları okunmaz, çeviriye gönderilmez. Yarım saniyeden uzun sürerse şeritler
        kaldırılır, ekran yakalama bırakılır; izlenen program öne gelince baştan okunur (çeviriler bellekte olduğu
        için hemen gelir). Emin olunamayan durumda (ve screen.pause_when_away kapalıysa) çeviri sürer.

        Öyle beklendikten sonra izlenen program öne gelir gelmez okunmaz: AWAY_BACK_S boyunca önde kaldığı
        görülünce okunur. Öteki programın penceresi kapanırken bir süre daha ekrandadır (Windows'un arama paneli
        kayarak kapanır): bir kayıtta dönüşteki ilk okuma kapanmakta olan paneli yakaladı; 4 yazısı
        okundu, 3'ü Google'a gitti, biri 0,4 sn şerit oldu. Kısa odak kaybında (şeritler duruyorken) beklenmez."""
        away, pid = False, 0
        guarded = bool(self.cfg.get("screen.pause_when_away", True))
        if guarded:
            try:
                away, pid = self.front.check(self._front_screen or self.live_rect)
                for new in self.front.take_new():
                    # (yanlış yere "bekliyor" denirse nedenini günlükten görebilmek için; yalnızca program adı)
                    log.info("Canlı çeviri: izlenen program %s", self.front.name(new) or "(adı öğrenilemedi)")
            except Exception:
                log.debug("Öndeki pencere öğrenilemedi", exc_info=True)
        if not away:
            if self._away_t:
                if self._away_hard and guarded:
                    if not self._away_back:
                        self._away_back = now
                        self._stats["dönüş beklemesi"] += 1
                    if now - self._away_back < self.AWAY_BACK_S:
                        return True               # izlenen program önde ama öteki pencere hâlâ kapanıyor olabilir
                waited = now - self._away_t
                hard = self._away_hard
                self._away_clear()
                if hard:
                    log.info("Canlı çeviri sürüyor: izlenen program yeniden önde (%d sn beklendi)", int(waited))
            return False
        self._away_back = 0.0                     # (dönüş beklenirken yine başka program öne geldi: baştan)
        if not self._away_t:
            self._away_t = now
        if not self._away_hard and now - self._away_t >= self.AWAY_SOFT_S:
            self._away_hard = True
            self._live_reset()                    # yoldaki çeviriler atılır; dönünce tüm ekran baştan okunur
            self._live_emit(self.live_rect, [], [])
            self.grabber.release()
            why = self.front.why
            if why == onde.WHY_HIDDEN:
                name = why
                log.info("Canlı çeviri bekliyor: izlenen programın ekranda duran penceresi yok (simge durumunda, "
                         "gizli ya da kapalı)")
            elif why == onde.WHY_DESKTOP:
                name = why
                log.info("Canlı çeviri bekliyor: ekranda yalnızca masaüstü var (bir program öne gelince başlar)")
            else:
                name = self.front.name(pid) or "başka bir program"
                log.info("Canlı çeviri bekliyor: önde başka bir program var (%s)", name)
            self._tell_away(name)
        return True

    def _away_clear(self) -> None:
        """Bekleme bitti (izlenen program önde ya da canlı çeviri kapandı/yeniden açıldı)."""
        told = self._away_hard
        self._away_t, self._away_hard, self._away_back = 0.0, False, 0.0
        if told:
            self._tell_away(None)

    def _tell_away(self, name) -> None:
        cb = self.on_away
        if cb is None:
            return
        try:
            cb(name)
        except Exception:
            log.debug("Bekleme durumu bildirilemedi", exc_info=True)

    def _live_keep_warm(self, now: float) -> None:
        """Canlı çeviri açıkken çeviri bağlantılarını açık tut: ilk altyazı da, bir kutudaki birkaç yeni yazı da el
        sıkışmayı beklemesin. Hangi bağlantının yoklanacağına çevirmen bakar (bkz. Translator.keep_warm); burada
        yalnızca ara ara sorulur. (Önceden "en son çeviriden 50 sn sonra" ısıtılıyordu; önbellekten gelen
        çeviriler de çeviri sayıldığı için ısıtma çoğu zaman hiç yapılmıyor, Google'a giden seyrek istekler soğuk
        bağlantıya denk geliyordu: ortalama 567 ms.)"""
        if not self._live_async() or now - self._tr_last < self.LIVE_WARM:
            return
        warm = getattr(self.translator, "keep_warm", None) or getattr(self.translator, "ping", None)
        if not callable(warm):
            return
        self._tr_last = now
        self._pool().submit(warm)

    def _live_async(self) -> bool:
        """Çeviri arka planda mı (sonuç kuyruktan gelir)? Yalnızca kendi iş parçacığında: kuyruğu o işler."""
        return threading.current_thread() is self and bool(self.cfg.get("screen.async_translate", True))

    @staticmethod
    def _tiles(values: np.ndarray, ny: int, nx: int, k: int, how: str) -> np.ndarray:
        th, tw = values.shape
        if ny * k != th or nx * k != tw:
            values = np.pad(values, ((0, ny * k - th), (0, nx * k - tw)))
        grid = values.reshape(ny, k, nx, k)
        return grid.mean(axis=(1, 3)) if how == "mean" else grid.sum(axis=(1, 3))

    def _live_mark_changes(self, arr: np.ndarray) -> None:
        step, k = self.LIVE_STEP, self.LIVE_TILE // self.LIVE_STEP
        small = arr[::step, ::step]
        c0, c1, c2 = small[..., 0], small[..., 1], small[..., 2]
        thumb = np.maximum(np.maximum(c0, c1), c2)    # en parlak kanal: renkli yazının (kırmızı, mor) değişimi de görünür
        low = np.minimum(np.minimum(c0, c1), c2)
        white = low >= self.LIVE_WHITE
        bright = low >= self.LIVE_SIG_BRIGHT
        prev_bright, prev_low = self._live_prev_bright, self._live_prev_low
        self._live_bright = bright                       # şeritlerin altındaki yazının izi bununla karşılaştırılır
        self._live_low, self._live_low_mean = low, None
        self._live_white_now = white                     # iz hâlâ yerinde mi: yazı azıcık sönükleşse de (fare çekildi)
        prev, prev_white = self._live_prev, self._live_prev_white
        th, tw = thumb.shape
        ny, nx = max(1, -(-th // k)), max(1, -(-tw // k))
        # Yazısı yerinde duran şeritlerin altı DONDURULUR: oradaki pikseller değişiklik hesabına bir önceki
        # hâlleriyle girer (bkz. _live_hold). İzler ve OCR gerçek görüntüye bakar.
        guard = sure_tiles = scene_before = None
        boxes, hold_t = [], 0.0
        self._live_held = self._live_muted = self._live_soon_n = 0
        self._live_holding, self._live_holding_wait = set(), []   # (bu bakışta tutulanlar aşağıda yeniden bulunur)
        if prev is not None and prev.shape == thumb.shape and prev_white is not None and not self._live_full \
                and prev_low is not None and prev_low.shape == low.shape and prev_bright is not None \
                and prev_bright.shape == bright.shape:
            scene_before = self._scene_tiles((ny, nx), self.HOLD_SCENE)
            hold_t = time.monotonic()
            boxes = self._live_hold(scene_before, k, hold_t)
            self._live_holding = {(s_["text"], tuple(s_["rect"])) for *_box, s_ in boxes
                                  if s_.get("sure") and "rect" in s_ and "text" in s_}
            self._live_holding_wait = [s_ for *_box, s_ in boxes if "text" not in s_ and "rect" in s_]
            if boxes:
                low, white, bright = low.copy(), white.copy(), bright.copy()
                guard, sure_tiles = np.zeros((ny, nx), dtype=bool), np.zeros((ny, nx), dtype=bool)
                for r0, r1, c0, c1, confirmed, _strip in boxes:
                    box = (slice(r0, r1), slice(c0, c1))
                    thumb[box], low[box], white[box], bright[box] = \
                        prev[box], prev_low[box], prev_white[box], prev_bright[box]
                    tiles_box = (slice(r0 // k, -(-r1 // k)), slice(c0 // k, -(-c1 // k)))
                    guard[tiles_box] = True
                    if confirmed:
                        sure_tiles[tiles_box] = True
        self._live_guard = guard                         # yerinde duran (tutulan) yazıların kareleri ya da None
        self._live_prev, self._live_prev_white = thumb, white
        self._live_prev_low, self._live_prev_bright = low, bright
        if prev is None or prev.shape != thumb.shape or prev_white is None or self._live_full:
            self._live_full = True
            self._live_pending = np.ones((ny, nx), dtype=bool)
            self._live_pending_text = np.zeros((ny, nx), dtype=bool)
            self._live_pending_new = np.zeros((ny, nx), dtype=bool)
            self._live_heat = np.zeros((ny, nx), dtype=np.float32)
            self._live_heat_slow = np.zeros((ny, nx), dtype=np.float32)
            self._live_white_heat = np.zeros((ny, nx), dtype=np.float32)
            self._live_white_slow = np.zeros((ny, nx), dtype=np.float32)
            self._live_change_frac = self._live_change_cold = 1.0
            self._live_rise = None
            self._live_quiet_until = np.zeros((ny, nx), np.float64)
            self._live_ref = thumb.astype(np.int16)
            self._live_act = np.zeros((ny, nx), dtype=np.float32)
            self._live_noise = 0.0
            self._live_still = np.zeros((ny, nx), dtype=np.uint8)
            self._live_differs = np.zeros((ny, nx), dtype=bool)
            self._live_differs_low = np.zeros((ny, nx), dtype=bool)
            self._live_busy = np.zeros((ny, nx), dtype=bool)
            self._live_busy_slow = np.zeros((ny, nx), dtype=np.float32)
            self._live_busy_since = np.zeros((ny, nx), dtype=np.float64)
            self._live_perp = np.zeros((ny, nx), dtype=bool)
            self._live_owed = np.zeros((ny, nx), dtype=bool)
            self._live_read_t = np.zeros((ny, nx), dtype=np.float64)
            self._live_loud_start, self._live_was_loud = 0.0, False
            self._rec_note("ilk kare", lambda: {"sekil": [ny, nx]})
            return
        # Beş kare haritası tek geçişte: fark, aydınlanma, yazı pikseli değişimi, yeni yazı pikseli, yeni parlak piksel
        thumb16 = thumb.astype(np.int16)
        diff = thumb16 - prev
        stack = np.zeros((5, ny * k, nx * k), np.int16)
        np.abs(diff, out=stack[0, :th, :tw])
        np.maximum(diff, 0, out=stack[1, :th, :tw])
        # Eşiği geçen piksel ancak açıklığı da belirgin değiştiyse sayılır: açıklığı tam eşikte duran yazının
        # pikselleri kareden kareye 1-2 basamak oynayınca (kenar yumuşatma, film greni) "yazı beliriyor" sayılıp
        # durulma hiç gelmiyor, her seferinde sürenin dolması bekleniyordu.
        if prev_low is not None and prev_low.shape == low.shape:
            delta = low.astype(np.int16) - prev_low
            up, moved = delta >= self.LIVE_FLIP_MIN, np.abs(delta) >= self.LIVE_FLIP_MIN
        else:
            up = moved = np.ones(low.shape, dtype=bool)
        stack[2, :th, :tw] = (white != prev_white) & moved
        stack[3, :th, :tw] = white & ~prev_white & up
        if prev_bright is not None and prev_bright.shape == white.shape:
            stack[4, :th, :tw] = bright & ~prev_bright & up
        sums = stack.reshape(5, ny, k, nx, k).sum(axis=(2, 4), dtype=np.int32)
        tiles = sums[0] / float(k * k)
        # Tüm ekran hafifçe titreşiyorsa (film greni, ışık) eşik biraz yükselir; ama sahne tümden değişince
        # (fark her yerde büyük) yine değişmiş sayılır.
        noise = float(np.median(tiles))
        limit = max(self.LIVE_DIFF, min(3.0 * noise, 15.0))
        changed = tiles > limit
        text_changed = sums[2] >= self.LIVE_WHITE_FLIPS
        # Kıpırdama (düşük eşik): yavaşça beliren soluk yazının bakıştan bakışa farkı "değişti" eşiğinin altında kalır.
        # Hep kıpırdayan sahne parçası (uzun vadede bakışların çoğunda kıpırdayan ya da LIVE_MOVE_S'dir aralıksız
        # kıpırdayan kare) beliren kutudan böyle ayrılır.
        now = time.monotonic()
        self._live_act, self._live_noise = tiles, noise
        busy = tiles > max(self.LIVE_STILL, 2.5 * noise)
        self._live_busy = busy
        streak = self._live_still
        if streak is None or streak.shape != changed.shape:
            streak = np.zeros(changed.shape, dtype=np.uint8)
        self._live_still = streak = np.where(busy, 0, np.minimum(streak, 250) + 1).astype(np.uint8)
        bslow = self._live_busy_slow
        if bslow is None or bslow.shape != changed.shape:
            bslow = self._live_busy_slow = np.zeros(changed.shape, dtype=np.float32)
        bslow *= 0.95
        bslow += 0.05 * busy
        since = self._live_busy_since
        if since is None or since.shape != changed.shape:
            since = np.zeros(changed.shape, dtype=np.float64)
        self._live_busy_since = since = np.where(busy, np.where(since > 0.0, since, now), 0.0)
        steady = bslow > self.LIVE_BURSTY
        old_slow = self._live_heat_slow
        if old_slow is not None and old_slow.shape == changed.shape:
            steady |= old_slow > self.LIVE_BURSTY
        self._live_perp = steady | (busy & (now - since >= self.LIVE_MOVE_S))
        # Son okunandan farklı ve kıpırdaması az önce bitmiş kareler okunmayı bekler: soluk yazı ve koyu zeminli
        # kutu da böyle yakalanır (beyaz piksel gerekmez). Hiç belirgin kıpırdamadan, yavaş yavaş değişmiş yer
        # (gökyüzü, ışık) sayılmaz; oranın "son okunan" görüntüsü sessizce tazelenir.
        ref = self._live_ref
        if ref is None or ref.shape != thumb.shape:
            ref = self._live_ref = thumb16.copy()
        cum = np.zeros((ny * k, nx * k), np.int16)
        np.abs(thumb16 - ref, out=cum[:th, :tw])
        gap = cum.reshape(ny, k, nx, k).sum(axis=(1, 3), dtype=np.int32) / float(k * k)
        differs = gap > limit
        differs_low = gap > max(1.2, self.GROW_DIFF * limit)
        fresh_still = differs & (streak >= 1) & (streak <= self.FRESH_TICKS) & ~steady
        waiting = self._live_pending
        drift = differs_low & (streak > self.DRIFT_TICKS)
        if waiting is not None and waiting.shape == drift.shape:
            drift &= ~waiting
        # Ekranın çoğu birden değişirken (menü açılıyor, sahne geçişi) gürültü yükselir; "değişti" ve
        # "kıpırdıyor" eşikleri de onunla yükselir. O sırada beliren küçük, soluk bir yazı (köşedeki "ESC Back") bu
        # eşiklerin altında kalır: karesi hiç "kıpırdadı" sayılmaz, uzun süredir durgun göründüğü için de değişikliği
        # "yavaş kayma" diye silinirdi (son okunan görüntüsü tazelenir) ve yazı bir daha değişene dek okunmazdı.
        # Örnek: satıcı ekranı açılırken (gürültü 22 → 4 → 2 → 1) köşede beliren "ESC Back" 25 sn
        # çevrilmedi. Geçiş başladıktan sonra hiç okunmamış, hep kıpırdayan sahne de olmayan karenin değişikliği
        # geçiş boyunca silinmez; ekran durulunca, kare hâlâ son okunandan farklıysa okunmayı bekler. Geçiş uzun
        # sürerse (dönen kamera, hep titreyen görüntü) kural LATE_WINDOW_S sonra kendiliğinden biter (eski davranış).
        loud = limit > self.LIVE_DIFF
        if loud and not self._live_was_loud:
            self._live_loud_start = now
        self._live_was_loud = loud
        late = None
        read_t = self._live_read_t
        if read_t is not None and read_t.shape == drift.shape and self._live_loud_start > 0.0 \
                and now - self._live_loud_start <= self.LATE_WINDOW_S:
            cand = ~steady & (read_t < self._live_loud_start)
            if waiting is not None and waiting.shape == cand.shape:
                cand &= ~waiting
            drift &= ~cand                        # (son okunan görüntü tazelenmez: değişiklik unutulmasın)
            if not loud:
                late = cand & differs & (streak > self.FRESH_TICKS)   # ekran duruldu: okunmayı bekler
        if drift.any():
            self._live_consume(drift)
            differs &= ~drift
            differs_low &= ~drift
        self._live_differs, self._live_differs_low = differs, differs_low
        if late is not None and late.any():
            fresh_still = fresh_still | late
            self._stats["geçişte değişen kare"] += int(late.sum())
        # Bu karede yazı beliriyor mu (aydınlanma, yeni beyaz pikseller)? Kararma (yazı kalkıyor) sayılmaz.
        brighter = sums[1] / float(k * k) > limit
        appeared = sums[3] >= self.LIVE_WHITE_FLIPS
        raw_changed, raw_text = changed, text_changed      # (uzun vadeli ısılar gerçek harekete göre işler)
        owed = self._live_owed
        if owed is None or owed.shape != changed.shape:
            owed = self._live_owed = np.zeros(changed.shape, dtype=bool)
        mute = None
        if guard is not None:
            # Yerinde duran yazının (altyazının) kareleri: yazının çevresinden görünen sahne kıpırdadıkça "değişti"
            # sayılıp yazı yeniden yeniden okunmasın (bkz. _live_hold).
            #  - Sık kıpırdayan sahnenin üstünde: yalnızca bir satır boyu (yan yana HOLD_RUN kare) beliren yeni yazı
            #    pikseli değişiklik sayılır (altına/üstüne yeni satır geldi).
            #  - Ara sıra değişen yerde, yazı bir kez daha aynı okunup doğrulandıysa: yalnızca yazı pikseli (beyaz)
            #    değişimi sayılır. Doğrulanmamış yazının çevresi eskisi gibi izlenir (durgun arayüzde yazının yanında
            #    beliren soluk satır kaçmaz).
            #  - Belirgin açıklık değişimi (HOLD_STRONG; yazının yanında beliren renkli ya da soluk yazı beyaz piksel
            #    vermez ama zeminden belirgin ayrılır, koyu sahnenin hafif kıpırtısı ayrılmaz): ara sıra değişen
            #    yerde yan yana iki karede görülürse sayılır. Sık kıpırdayan sahnede (dönen kamera: her yer belirgin
            #    değişir) sayılmaz ama yazının tutma süresi kısalır: en geç HOLD_SOON_S sonra bir kez daha okunur.
            scene_t = scene_before if scene_before is not None else np.zeros_like(guard)
            strong = self._tiles(np.abs(diff) >= self.HOLD_STRONG, ny, nx, k, "sum") >= self.LIVE_WHITE_FLIPS
            mute = guard & scene_t & ~_wide_runs(appeared, self.HOLD_RUN)
            mute |= sure_tiles & ~scene_t & ~(text_changed | appeared | _wide_runs(strong, 2))
            busy_scene = _wide_runs(strong, self.HOLD_RUN) & scene_t
            if busy_scene.any():
                for r0, r1, c0, c1, _confirmed, strip in boxes:
                    # Erken yoklama yalnızca küçük yazıda (yeniden okuması ucuz: kısa satır): büyük yazıyı
                    # (iki-üç satırlık altyazı; okuması 0,2-0,5 sn) arkasındaki her hareket için yeniden okumak,
                    # önlenmek istenen şeyin ta kendisi. Bir kayıtta bu kural, sahnenin olağan hareketiyle
                    # tutmayı bir saniyede bitiriyordu.
                    area = (r1 - r0) * (c1 - c0) * step * step
                    part = min(1.0, max(0.0, (area - self.HOLD_SOON_AREA) / (3.0 * self.HOLD_SOON_AREA)))
                    soon = hold_t - (self.HOLD_MAX_S - self.HOLD_SOON_S) * (1.0 - part)
                    if strip.get("seen", 0.0) > soon and busy_scene[r0 // k:-(-r1 // k), c0 // k:-(-c1 // k)].any():
                        strip["seen"] = soon
                        self._live_soon_n += 1
            if mute.any():
                # Görmezden gelinen değişiklik unutulmaz: yazı kalkınca ya da süresi dolunca (HOLD_MAX_S) okunur
                owed |= mute & (changed | text_changed | fresh_still)
                changed, text_changed = changed & ~mute, text_changed & ~mute
                appeared, brighter, fresh_still = appeared & ~mute, brighter & ~mute, fresh_still & ~mute
                sums[4][mute] = 0
                self._live_consume(mute & (differs_low | differs))
                differs, differs_low = differs & ~mute, differs_low & ~mute
                self._live_differs, self._live_differs_low = differs, differs_low
                self._live_muted = int(mute.sum())
        release = owed if mute is None else owed & ~mute
        if release.any():
            changed = changed | release
            owed &= ~release
        if self._live_heat is None or self._live_heat.shape != changed.shape:
            self._live_heat = np.zeros(changed.shape, dtype=np.float32)
            self._live_white_heat = np.zeros(changed.shape, dtype=np.float32)
        slow = self._live_heat_slow
        if slow is None or slow.shape != changed.shape:
            slow = self._live_heat_slow = np.zeros(changed.shape, dtype=np.float32)
        calm_white = self._live_white_heat <= 0.1     # son zamanlarda yazı pikseli değişmemiş (parlayıp sönmeyen) yer
        wslow = self._live_white_slow
        if wslow is None or wslow.shape != changed.shape:
            wslow = self._live_white_slow = np.zeros(changed.shape, dtype=np.float32)
        # Yazının "hâlâ belirdiği" kareler (okuma bunlar durulunca yapılır): yeni yazı pikseli (170'i geçen), yeni
        # parlak piksel (200'ü geçen: beliren yazı parlamayı sürdürüyor) ya da durgun zeminde aydınlanma (açılan
        # kutu). Sahnenin sık kıpırdayan yerindeki aydınlanma sayılmaz (uzun vadeli ısı): önceden kısa
        # vadeli ısıya bakılıyordu; altyazının arkasındaki sahne ara sıra kıpırdadıkça okuma hep en uzun süre
        # bekletiliyor, sık bakınca da (0,05 sn) beliren kutu üç karede "hep kıpırdıyor" sayılıp yarım okunuyordu.
        self._live_rise = (brighter, appeared, appeared | (sums[4] >= self.LIVE_WHITE_FLIPS),
                           brighter & (slow <= self.LIVE_CALM))
        slow *= 0.95
        slow += 0.05 * raw_changed
        self._live_heat *= 0.8
        self._live_heat += 0.2 * raw_changed
        self._live_white_heat *= 0.8
        self._live_white_heat += 0.2 * raw_text
        wslow *= 0.98
        wslow += 0.02 * raw_text
        self._live_change_frac = float(changed.mean())
        self._live_change_cold = float((changed & (self._live_heat <= 0.45)).mean())
        q = self._live_quiet_until
        if q is None or q.shape != changed.shape:
            self._live_quiet_until = np.zeros(changed.shape, np.float64)
        else:
            # Sessizliği yalnızca YAZI belirtisi bozar: bir sıra karede birden yazı pikseli değiştiyse (altyazı geldi
            # ya da gitti). Önceden geniş bir yerin birden değişmesi de bozuyordu (açılan kutu için):
            # satıcının her hareketi de öyle olduğundan karakter hiç susmuyordu. Açılan kutu artık susturulmuyor
            # (bkz. _live_account), bu kurala gerek kalmadı.
            wide = _wide_runs(text_changed, 4)
            empty = self._live_empty
            if empty is not None and empty.shape == wide.shape:
                # Üst üste boşuna okunan yerin sessizliğini (ve sayacını) yalnızca uzun süredir yazı pikseli
                # kıpırdamamış bir yerde beliren yeni yazı pikseli bozar (kısa altyazı da). Karakterin beyaz saçı,
                # madalyası durup yeniden kıpırdayınca "yeni yazı" sayılmasın diye uzun vadeli ısıya bakılır.
                # (Sayaç sıfırlanmaz, yalnızca bir okumalık izin çıkar: yazı okunursa sayaç zaten sıfırlanır, okunmazsa
                # yer yeniden ve en uzun süreyle susar.)
                fresh = appeared & calm_white & (wslow <= self.LIVE_WHITE_CALM)
                wide &= empty < self.EMPTY_MUTE
                wide |= fresh
            if wide.any():
                q[wide] = 0.0        # geniş bir yer birden değişti (altyazı, açılan kutu): sessizlik biter
        if self._live_pending is None or self._live_pending.shape != changed.shape:
            self._live_pending = changed | text_changed | fresh_still
            self._live_pending_text = text_changed
            self._live_pending_new = appeared.copy()
        else:
            self._live_pending |= changed | text_changed | fresh_still
            self._live_pending_text |= text_changed
            if self._live_pending_new is None or self._live_pending_new.shape != appeared.shape:
                self._live_pending_new = appeared.copy()
            else:
                self._live_pending_new |= appeared
        rec = self._rec
        if rec is not None:
            try:
                bits = np.zeros(changed.shape, np.uint8)        # bu karede ne oldu (bit bit)
                maps = [changed, text_changed, appeared, brighter, fresh_still, drift]
                if mute is not None:                            # (duran yazı varken: görmezden gelinen kareler)
                    maps.append(mute)
                for bit, m in enumerate(maps):
                    bits |= (m.astype(np.uint8) << np.uint8(bit))
                rec.arrays(fark=kayit.quantize(tiles, 4.0), birikim=kayit.quantize(gap, 4.0),
                           beyaz=kayit.quantize(sums[2], 1.0), yeni=kayit.quantize(sums[3], 1.0),
                           parlak=kayit.quantize(sums[4], 1.0), degisim=bits,
                           iz=kayit.tile_signature(thumb, ny, nx, k))
                rec.scalar(gurultu=round(noise, 2), esik=round(limit, 2), kare=1, tutulan=int(self._live_held),
                           susan=int(self._live_muted), erken=int(self._live_soon_n))
            except Exception:
                log.debug("Kara kutu: kare haritaları yazılamadı", exc_info=True)

    HOLD_LOST = 0.02        # yazının piksellerinden en çok bu kadarı eksikse (ya da 2 piksel) yazı yerinde sayılır
    HOLD_NEW = 0.02         # ... ve durgun zeminde en çok bu kadar yeni çok açık piksel varsa
    HOLD_NEW_SCENE = 0.12   # ... kıpırdayan sahnenin üstünde (arkadan geçen parlak şeyler) bu kadar
    HOLD_CLUSTER = 2        # ... ve bir harf boyu pencerede en çok bu kadar piksel değiştiyse (çoğu: harf/rakam değişti)
    HOLD_RUN = 3            # tutulan yazının karelerinde yan yana bu kadar karede beliren yazı pikseli: yeni satır
    HOLD_STRONG = 24        # bir pikselin açıklığı bir bakışta bu kadar değiştiyse "belirgin" (beliren renkli/soluk
    #                         yazı; soluk gri açıklama zeminden ~90 açık, 0,3 sn'de belirirken bakış başına ~30)
    HOLD_SCENE = 0.08       # uzun vadeli ısısı bundan yüksek kare (bakışların ~%8'inde değişiyor) yazının arkasındaki
    #                         sahnedir; altı arada bir değişen yer (liste: her satır bir kez) durgun arayüzdür
    HOLD_MAX_S = 4.0        # yazı, son okunuşundan en çok bu kadar süre sonrasına dek "duruyor" sayılır; sonra bir kez
    #                         daha okunur (görmezden gelinen küçük bir değişiklik en çok bu kadar gecikir)
    HOLD_SOON_S = 1.0       # ... kareleri belirgin biçimde değiştiyse (dönen kamera, yanında beliren renkli yazı) bu kadar
    HOLD_SOON_AREA = 40_000  # ... yalnızca bu alandan (ekran pikseli²: kısa tek satır) küçük yazıda; dört katından
    #                          büyük yazıda (iki-üç satırlık altyazı) hiç kısalmaz, arası orantılı

    def _scene_tiles(self, shape, level: float | None = None) -> np.ndarray | None:
        """Sahne (hep ya da sık kıpırdayan) kareler, bir önceki bakışın durumuna göre."""
        level = self.LIVE_CALM if level is None else level
        out = None
        for part in (self._live_perp, self._live_heat_slow):
            if part is not None and part.shape == shape:
                cur = part if part.dtype == bool else part > level
                out = cur.copy() if out is None else out | cur
        return out

    def _sig_delta(self, b: dict):
        """Şeridin altındaki yazının izine göre şimdiki fark: (izdeki piksel sayısı, eksilen pikseller, yeni
        pikseller); iz yoksa ya da ölçülemiyorsa None. Birebir karşılaştırılır (kayma payı yok): bir-iki piksel
        kaymış yazı "yerinde" değildir.

        Gerçek ölçü (bir kaydın okuma kırpıntıları, art arda iki okumada aynı yerde aynı okunan 38
        yazı; JPEG gürültüsüyle, yani üst sınır): yerinde duran yazıda beyaz izden eksilen 0, yeni 0-3 piksel
        (444'te); soluk izden eksilen 0-3, yeni 0-14 (725'te), bir harf boyu pencerede en çok 1-3 piksel. İmleçle
        1-2 piksel kayan kutuda ("Black Cat Band") eksilen %22, pencerede 10 piksel."""
        sig = b.get("sig")
        if sig is None:
            return None
        ref = sig[4]
        base = int(np.count_nonzero(ref))
        if base < self.LIVE_SIG_MIN:
            return None
        loose, strict = self._sig_now(sig, strict=False), self._sig_now(sig, strict=True)
        if loose is None or strict is None:
            return None
        return base, ref & ~loose, strict & ~ref

    def _text_intact(self, b: dict, scene: np.ndarray | None, k: int) -> tuple[bool, bool]:
        """(Şeridin altındaki yazı piksel piksel yerinde mi, kıpırdayan sahnenin üstünde mi?) İzine göre.

        _sig_gone'dan çok daha sıkıdır: tek bir rakamın değişmesi de ("Dalga 3" → "Dalga 4") yazıyı "yerinde değil"
        yapar: toplamda az da olsa BİR ARADA (bir harf boyu pencerede) üç piksel eksildiyse ya da belirdiyse yazı
        değişmiştir; dağınık tek tük piksel (kumlanma, kenar titremesi) sayılmaz. Kıpırdayan sahnenin üstünde yeni
        çok açık piksele (arkadan geçen parlak şey) izin vardır; yazının kendi piksellerinin eksilmesine yok."""
        delta = self._sig_delta(b)
        if delta is None:
            return False, False
        base, lost_px, new_px = delta
        r0, r1, c0, c1 = b["sig"][:4]
        lost, new = int(np.count_nonzero(lost_px)), int(np.count_nonzero(new_px))
        moving = scene is not None and bool(scene[r0 // k:max(r0 // k + 1, -(-r1 // k)),
                                                  c0 // k:max(c0 // k + 1, -(-c1 // k))].any())
        if lost > max(2.0, self.HOLD_LOST * base):
            return False, moving
        if moving:
            return new <= max(3.0, self.HOLD_NEW_SCENE * base) and _cluster_max(lost_px) <= self.HOLD_CLUSTER, moving
        return new <= max(2.0, self.HOLD_NEW * base) and _cluster_max(lost_px | new_px) <= self.HOLD_CLUSTER, moving

    def _live_hold(self, scene: np.ndarray | None, k: int, now: float) -> list[tuple]:
        """Yerinde duran yazıların karşılaştırma görüntüsündeki kutuları: [(satır0, satır1, sütun0, sütun1, bir kez
        daha aynı okunup doğrulanmış mı, şerit)].

        Ölçüm: okuma süresinin üçte biri (72,7 sn'nin 23,9 sn'si) ekranda zaten çevrilmiş
        duran yazıyı yeniden okumaya gitti; diyalog sahnesinde üçte ikisi. Mudtooth'un üç satırlık altyazısı ekranda
        durduğu 10 saniyede 14 kez (her biri 0,2-0,5 sn, toplam 4,4 sn) yeniden okundu: arkasındaki sahne
        kıpırdadıkça kareleri "değişti" sayılıyordu (69 bakışın 69'unda). Okuyucu o sırada meşgul olduğu için
        sıradaki altyazı da gecikiyor, her okumada kutusu birkaç piksel başka çıktığı için şerit de titriyordu (6 kez
        yeniden çizildi). Oysa yazının değişip değişmediği izinden zaten biliniyor.

        Yazısı yerinde duran şeridin altındaki pikseller değişiklik hesabına katılmaz (dondurulur), karelerindeki
        değişiklik de yazı belirtisi değilse sayılmaz (bkz. _live_mark_changes). Yazı değişince ya da kalkınca iz
        bozulur, tutma biter, o kareler okunur. Koşullar:
          - yazı piksel piksel yerinde (_text_intact),
          - kıpırdayan sahnenin üstünde YA DA bir kez daha okunmuş ve aynı çıkmış (durgun arayüzde ilk değişiklik
            eskisi gibi okunur: yazının yanında beliren soluk satır kaçmaz),
          - son okunuşundan bu yana en çok HOLD_MAX_S geçmiş (sonra bir kez daha okunur).
        Çevirisi beklenen yazı da (şeridi daha konmadı) böyle tutulur: beklerken yeniden okunmaz, okuyucu boş kalır,
        çeviri gelir gelmez şerit konur."""
        if not self.cfg.get("screen.hold_strips", True) or not (self._live_blocks or self._live_waiting):
            return []
        boxes = []
        for b in list(self._live_blocks) + list(self._live_waiting):
            if now - float(b.get("seen", 0.0)) > self.HOLD_MAX_S:
                continue
            intact, moving = self._text_intact(b, scene, k)
            confirmed = int(b.get("same", 0)) >= 1
            if intact and (moving or confirmed):
                boxes.append(tuple(b["sig"][:4]) + (confirmed, b))
        self._live_held = len(boxes)
        if boxes:
            self._stats["tutulan şerit"] += len(boxes)
        return boxes

    def _held_at(self, x: float, y: float, w: float, h: float) -> dict | None:
        """Bu kutu (ekran koordinatı) şu an TUTULAN bir şeridin içinde mi? (o şerit; değilse None)

        Tutulan şerit: yazısı piksel piksel yerinde, okunuşu kesin, son okunuşu taze (bkz. _live_hold). Yanında ya da
        arkasında bir şey değişip orası okununca şeridin kendisi baştan sona yeniden okunmaz: bölge onun için
        büyümez, içinden okunan parça yeni yazı sayılmaz. Değişikliğin okunması böylece 0,2-0,5 sn yerine 0,02-0,05
        sn sürer; orada gerçekten yeni bir yazı varsa (şeridin dışına taşan) o yine okunur. Şeridin tamamı tutma
        süresi dolunca (HOLD_MAX_S) bir kez yoklanır."""
        if not self._live_holding and not self._live_holding_wait:
            return None
        held = [b for b in self._live_blocks if (b["text"], tuple(b["rect"])) in self._live_holding] \
            if self._live_holding else []
        # Çevirisi BEKLENEN yazı da öyledir (izi yerinde, kıpırdayan sahnenin üstünde): çevirisi gelmeden bir daha
        # okunursa ancak aynı yazının başka bir okunuşu çıkar. Önceden yanındaki bir değişiklik okunurken bölge
        # ona doğru büyüyor, o okunuş ("Lucky now. For you…") ayrı bir yazı diye çeviriye gidiyor, sonra gelip
        # doğru şeridin yerine geçiyordu (ikisi de çevrildi: "Ill warn you…" / "I'll warn
        # you…"). Şeridi konunca olağan "bir kez daha oku" onu zaten yoklar.
        for b in held + [wb for wb in self._live_holding_wait if any(wb is cur for cur in self._live_waiting)]:
            bx, by, bw, bh = b["rect"]
            lh = max(8.0, float(b.get("line_h") or 0.0))
            # (çoğu şeridin içinde, kenarları da en çok yarım satır taşıyor: OCR'ın kutusu okumadan okumaya oynar.
            # Şeridin altına/üstüne gelen yeni satır ya da onu da içine alan okunuş "içinde" değildir.)
            if _rect_overlap((x, y, w, h), b["rect"]) >= 0.7 and y >= by - 0.5 * lh and y + h <= by + bh + 0.5 * lh \
                    and x >= bx - 2.0 * lh and x + w <= bx + bw + 2.0 * lh:
                return b
        return None

    def _live_settled(self, mask: np.ndarray) -> bool:
        """Okunacak yerde (ve hemen çevresinde) bu karede yazı belirmiyor, aydınlanmıyor mu?
        Sık kıpırdayan yerde (konuşan karakterin önündeki altyazı) yalnızca yeni beyaz/parlak pikseller sayılır
        (bkz. _live_mark_changes)."""
        rise = self._live_rise
        if rise is None:
            return True                   # yeni kare yok: ekran durgun
        white, calm = rise[2], rise[3]
        if white.shape != mask.shape:
            return True
        near = mask.copy()
        near[1:] |= mask[:-1]
        near[:-1] |= mask[1:]
        wide = near.copy()
        wide[:, 1:] |= near[:, :-1]
        wide[:, :-1] |= near[:, 1:]
        # Okunacak yerde bu bakışta hâlâ bir şey değişiyorsa (kutu beliriyor, kayarak yerine oturuyor; koyu zeminli
        # kutu altını KARARTIR, aşağıdaki "aydınlanma" bunu görmez) durulmamıştır. Hep kıpırdayan sahnenin kareleri
        # sayılmaz. Örnek: yarı saydam kutu okunuyor ("imeworn nguen"), önbellekten anında gelen şerit de kayarak
        # yerine oturan kutunun 25 piksel üstüne konuyordu. Okunacak karelerin kendisi kıpırdıyorsa bitene kadar
        # (daha uzun) beklenebilir; yalnızca komşuları kıpırdıyorsa (yandaki başka bir şey de olabilir) kısa sınır.
        busy, perp = self._live_busy, self._live_perp
        if busy is not None and perp is not None and busy.shape == mask.shape and perp.shape == mask.shape:
            moving = busy & ~perp
            barren = self._barren()
            if barren is not None and barren.shape == mask.shape:
                moving &= ~barren                 # yazısız olduğu öğrenilmiş yer (karakter) beklenmez
            still = self._live_still
            if still is None or still.shape != mask.shape:
                still = None
            own = moving & mask
            if own.any():
                # Kutunun yalnızca küçük bir parçası kıpırdamayı sürdürüyor, kalanı iki bakıştır durgunsa beliren
                # kutu değil, kutunun içindeki hareketli bir şeydir (dönen eşya resmi, parlayan çerçeve, geri sayım):
                # yazı durmuştur, okunur. Belirme/kayma kutunun bütün karelerini birden kıpırdatır.
                n_own, n_all = int(own.sum()), int(mask.sum())
                small_part = (still is not None and n_all >= 8 and n_own <= max(1, n_all // 8)
                              and not (mask & ~own & ~perp & (still < 2)).any())
                if not small_part:
                    self._live_wait_calm = True
                    return False
            elif (moving & wide).any():
                if still is not None and (mask & (still <= 1) & ~perp).any():
                    self._live_wait_calm = True   # kendi kareleri de daha yeni durdu: aynı kutunun son kareleri
                return False
        if (white & mask).any():
            return False                  # okunacak karelerin kendisinde yazı pikselleri hâlâ beliriyor
        return not bool((calm & wide).any())   # çevresinde (bir kare pay) durgun zemin aydınlanıyor: kutu açılıyor

    def _live_wait(self, started: float) -> bool:
        """Durulmayı beklemeye devam edilsin mi? En çok screen.settle_max_s (0,2 sn) beklenir; beklerken bir
        sonraki bakış hemen gelir (screen.live_wait_interval_s). Önceden beklemenin üst sınırı 0,5 sn'ydi
        ve imleç seçeneklerin üstünde gezindikçe (çerçeve parlıyor) ya da arkadaki sahne kıpırdadıkça hep sonuna
        kadar bekleniyordu; çevirisi hazır seçenekler bile 0,9 sn'de geliyordu. Remnant 2'de kutu ve altyazı
        0,15-0,25 sn'de beliriyor: 0,2 sn sonra okumak yeter, yarım okunduysa şeridin ardından yapılan yeniden
        okuma düzeltir."""
        limit = float(self.cfg.get("screen.settle_max_s", 0.2) or 0.0)
        if limit <= 0 or self.grabber.last_backend == "GDI":
            return False   # (GDI'da saniyede bir bakılıyor: beklemek bir saniye daha geciktirirdi)
        if self._live_wait_calm:
            # Durgun yerde açılan kutu hâlâ beliriyor ya da kayıyor (bkz. _live_settled): bitince hemen okunur, o yüzden
            # daha uzun beklenebilir (screen.settle_calm_max_s). Hep kıpırdayan sahnenin önündeki altyazıda eski
            # (kısa) sınır geçerli: orada "bitti" anlaşılamaz.
            limit = max(limit, float(self.cfg.get("screen.settle_calm_max_s", 0.6) or 0.0))
        if self._live_wait_t and started - self._live_wait_seen > self.WAIT_GAP:
            self._live_wait_t = 0.0               # önceki bekleme okuma olmadan bitmiş: yenisi baştan sayılır
        self._live_wait_seen = started
        if not self._live_wait_t:
            self._live_wait_t = started
        if started - self._live_wait_t < limit - 0.005:
            self._stats["bekleme"] += 1
            self._live_soon = True
            return True
        return False

    def _wait_clocks(self, shape) -> tuple[np.ndarray, np.ndarray]:
        since, tick = self._live_wait_since, self._live_wait_tick
        if since is None or tick is None or since.shape != shape or tick.shape != shape:
            since = self._live_wait_since = np.zeros(shape, dtype=np.float64)
            tick = self._live_wait_tick = np.zeros(shape, dtype=np.float64)
        return since, tick

    def _live_judge(self, big: np.ndarray, started: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Okunacak öbekleri ayırır: (durulmuş olanlar, beklemesi dolduğu için olduğu gibi okunacaklar, hâlâ
        beklenenler). Her öbek kendi başına durulur ve kendi süresini bekler: okunacak karelerin kendisi hâlâ
        değişiyorsa screen.settle_calm_max_s (0,6 sn), yalnızca çevresi kıpırdıyorsa screen.settle_max_s (0,2 sn).

        Önceden bekleme süresi tek bir saatle tutuluyor ve yalnızca okuma yapılınca sıfırlanıyordu: bir
        yerin durulması beklenirken orası okunmadan vazgeçilirse (hep kıpırdayan yer sayıldı, susturuldu) saat
        çalışmaya devam ediyor, sonra açılan ilk kutu "yeterince beklendi" diye daha belirirken okunuyordu
        (yarı saydam kutudan "imeworn nguen" gibi okumalar). Yanıp sönen bir çerçeve beklenirken açılan kutu da
        çerçevenin süresini paylaşıyordu."""
        none = np.zeros_like(big)
        self._live_wait_calm = False
        if self._live_settled(big):
            return big, none, none
        whole_calm = self._live_wait_calm
        ready = none.copy()
        parts: list[tuple[np.ndarray, bool]] = []
        boxes = [] if int(big.sum()) > 600 else self._tile_boxes(big)   # (ekranın büyük kısmı: öbeklere ayrılmaz)
        if len(boxes) < 2:
            parts.append((big, whole_calm))
        else:
            for c0, r0, c1, r1 in boxes:
                part = none.copy()
                part[r0:r1, c0:c1] = big[r0:r1, c0:c1]
                self._live_wait_calm = False
                if self._live_settled(part):
                    ready |= part
                else:
                    parts.append((part, self._live_wait_calm))
        limit = float(self.cfg.get("screen.settle_max_s", 0.2) or 0.0)
        if limit <= 0 or self.grabber.last_backend == "GDI":
            # (GDI'da saniyede bir bakılıyor: beklemek bir saniye daha geciktirirdi)
            forced = none.copy()
            for part, _calm in parts:
                forced |= part
            self._live_wait_calm = False
            return ready, forced, none
        calm_limit = max(limit, float(self.cfg.get("screen.settle_calm_max_s", 0.6) or 0.0))
        since, tick = self._wait_clocks(big.shape)
        stale = (tick > 0.0) & (started - tick > self.WAIT_GAP)
        since[stale] = 0.0
        tick[stale] = 0.0
        forced, waiting = none.copy(), none.copy()
        any_calm = False
        for part, calm in parts:
            since[part & (since == 0.0)] = started
            tick[part] = started
            if started - float(since[part].min()) < (calm_limit if calm else limit) - 0.005:
                waiting |= part
                any_calm = any_calm or calm
            else:
                forced |= part
        self._live_wait_calm = any_calm
        return ready, forced, waiting

    REGION_MAX = 6          # bir okumada en çok bu kadar ayrı bölge (fazlası: tüm ekran)
    REGION_JOIN = 8         # aynı satırlardaki iki değişiklik arası bu kadar kareden azsa tek bölge (satırın parçaları)
    JOIN_EXTRA = 24         # ... ve birleşince araya giren boş alan en çok bu kadar kareyse (ya da küçüğünün yarısıysa):
    #                         ayrı bir okumanın sabit bedeli (10-15 ms) aşağı yukarı bu kadar karenin okunmasına denk

    def _tile_boxes(self, mask: np.ndarray) -> list[list[int]]:
        """Değişen karelerin öbekleri, kare cinsinden kutular [c0, r0, c1, r1] (bitiş hariç). Bir kare boşluk
        atlanır (yazının arasındaki boş kare); aynı satırlardaki yakın parçalar (bir yazı satırının değişmiş
        sayılmayan karesiyle bölünmüş iki yanı) tek kutudur."""
        ny, nx = mask.shape
        seen = np.zeros_like(mask)
        boxes: list[list[int]] = []
        for r, c in zip(*np.nonzero(mask)):
            if seen[r, c]:
                continue
            stack = [(int(r), int(c))]
            seen[r, c] = True
            r0 = r1 = int(r)
            c0 = c1 = int(c)
            while stack:
                y, x = stack.pop()
                r0, r1, c0, c1 = min(r0, y), max(r1, y), min(c0, x), max(c1, x)
                for yy in range(max(0, y - 2), min(ny, y + 3)):
                    for xx in range(max(0, x - 2), min(nx, x + 3)):
                        if mask[yy, xx] and not seen[yy, xx]:
                            seen[yy, xx] = True
                            stack.append((yy, xx))
            boxes.append([c0, r0, c1 + 1, r1 + 1])
        changed = True
        while changed:                        # (her geçiş kutu sayısı × kalan kutu: dağınık yüzlerce kare de hızlı)
            changed = False
            out: list[list[int]] = []
            for b in boxes:
                for a in out:
                    rows = min(a[3], b[3]) - max(a[1], b[1])
                    gap = max(a[0], b[0]) - min(a[2], b[2])
                    # (aynı satırlarda: kısa olanın en az yarısı ötekiyle aynı hizada. Köşesinden değen iki ayrı şey,
                    # ör. açılan kutu ile çerçevesi yanan hücre, tek kutu yapılıp aradaki boşlukla birlikte okunmasın)
                    if 2 * rows >= min(a[3] - a[1], b[3] - b[1]) and rows > 0 and gap < self.REGION_JOIN:
                        # Birleşince araya giren boş alan büyükse birleşmez: iki ayrı şeydir, ayrı ayrı okunmaları
                        # aradaki boşluğu okumaktan ucuzdur. Örnek: açılan eşya kutusu, 5-6
                        # kare ötedeki karakterin kolundaki parıltıyla tek bölge yapılıp 2496x1456 (3,6 megapiksel,
                        # 360 ms) okunuyordu; kutunun kendisi 1,2 megapiksel. Yeni yazı bulan okumalar ortalama 1,9
                        # megapikseldi. Bir yazı satırının iki yanı (aradaki boşluk küçük) yine birleşir.
                        area_a, area_b = (a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1])
                        joined = (max(a[2], b[2]) - min(a[0], b[0])) * (max(a[3], b[3]) - min(a[1], b[1]))
                        if joined - area_a - area_b > max(self.JOIN_EXTRA, 0.5 * min(area_a, area_b)):
                            continue
                        a[:] = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
                        changed = True
                        break
                else:
                    out.append(list(b))
            boxes = out
        return boxes

    LIVE_MINOR_GAP = 0.5    # tek tük değişen kareler (ışıltı, sayaç) en çok bu aralıkla okunur (sn)
    MINOR_BOXES = 3         # ... ve bir okumada en çok bu kadarı

    def _live_split(self, mask: np.ndarray) -> tuple[np.ndarray, list[list[int]]]:
        """Kareleri yazıya benzeyen öbekler (en az üç kare: altyazı, kutu, seçenek) ile tek tük karelerin kutuları
        (ışıltı, sayaç, simge; büyükten küçüğe) olarak ayırır."""
        if int(mask.sum()) > 600:
            return mask, []
        big = np.zeros_like(mask)
        small = []
        for box in self._tile_boxes(mask):
            c0, r0, c1, r1 = box
            n = int(mask[r0:r1, c0:c1].sum())
            if n >= 3:
                big[r0:r1, c0:c1] = mask[r0:r1, c0:c1]
            else:
                small.append((n, box))
        small.sort(key=lambda it: -it[0])
        return big, [box for _n, box in small]

    def _live_pick(self, mask: np.ndarray, started: float) -> tuple[np.ndarray | None, bool, bool]:
        """Okunmayı bekleyen karelerden bu bakışta okunacakları seçer: (kareler ya da None, bekleniyor mu, tek tük mü).

        Yazıya benzeyen öbekler (en az üç kare) durulur durulmaz okunur; her öbek kendi başına durulur, hiçbiri
        durulmadıysa en çok screen.settle_max_s beklenir. Tek tük kareler (parlayıp sönen ışıltı, değişen sayaç)
        yalnızca başka iş yokken, en çok LIVE_MINOR_GAP'te bir ve birkaçı birden okunur.

        Önceden değişen her şey tek okumada, hepsi birden durulunca okunuyordu: ekranın bir köşesinde
        parlayıp sönen bir şey varken açılan kutu ve altyazı hep en uzun süre (0,5 sn) bekletiliyor, sonra da
        ışıltılarla birlikte okunup bir o kadar daha gecikiyordu (günlük: yarım dakikada ~100 bekleme)."""
        self._live_forced = False
        self._live_wait_calm = False
        big, small = self._live_split(mask)
        if big.any():
            ready, forced, waiting = self._live_judge(big, started)
            target = ready | forced
            if not target.any():
                self._stats["bekleme"] += 1
                self._live_soon = True
                return None, True, False          # hâlâ beliriyor: az sonra
            if forced.any():
                self._live_forced = True          # yeterince beklendi: olduğu gibi okunur
                self._stats["zorla okuma"] += 1
            if waiting.any():
                self._live_soon = True            # kalan öbekler durulunca (hemen sonraki bakışlarda) okunur
            return target, False, False
        rise = self._live_rise
        busy, perp = self._live_busy, self._live_perp
        if busy is None or perp is None or busy.shape != mask.shape or perp.shape != mask.shape \
                or float(self.cfg.get("screen.settle_max_s", 0.2) or 0.0) <= 0 or self.grabber.last_backend == "GDI":
            moving = None                         # (durulma beklemesi kapalı ya da saniyede bir bakılıyor)
        else:
            moving = busy & ~perp
        boxes = []
        for c0, r0, c1, r1 in small:
            if rise is not None and rise[2].shape == mask.shape and (rise[2][r0:r1, c0:c1] & mask[r0:r1, c0:c1]).any():
                continue                          # bu karede parlıyor: durulunca
            if moving is not None and (moving[r0:r1, c0:c1] & mask[r0:r1, c0:c1]).any():
                continue                          # bu bakışta hâlâ değişiyor (beliren kutunun ilk kareleri): durulunca
            boxes.append((c0, r0, c1, r1))
        if not boxes:
            return None, False, True
        if started < self._live_minor_next:
            gate = self._live_minor_next
            self._live_gate_t = min(self._live_gate_t, gate) if self._live_gate_t else gate
            return None, False, True
        self._live_minor_next = started + self.LIVE_MINOR_GAP
        target = np.zeros_like(mask)
        for c0, r0, c1, r1 in boxes[:self.MINOR_BOXES]:
            target[r0:r1, c0:c1] = mask[r0:r1, c0:c1]
        return target, False, True

    def _settled_read(self, target: np.ndarray) -> bool:
        """Seçilen yer gerçekten durulmuş olarak mı okunuyor (bekleme süresi dolduğu için değil ve hep kıpırdayan
        sahnenin üstünde değil)? Öyleyse şeridin ardından yapılan "bir kez daha oku" gerekmez: orada bir şey
        değişirse zaten yeniden okunur."""
        perp = self._live_perp
        if self._live_forced or perp is None or perp.shape != target.shape or self._live_rise is None:
            return False
        return not bool((target & perp).any())

    def _live_grow(self, seed: np.ndarray) -> np.ndarray:
        """Okunacak karelere, onlarla birlikte değişmiş komşularını katar: açılan kutunun tamamı tek seferde okunur.

        Katılanlar: son okunandan farklı, şu an kıpırdamayan, hep kıpırdayan sahneye ait olmayan kareler. Eski
        tanı kayıtları: okuma beyaz sayıların çevresiyle sınırlı kalıyor, soluk gri satırın başı ("Increases", "and
        will") bölgenin dışında kalıp yarım çevriliyordu.

        Yazısız olduğu için sessize alınmış kare (soldaki karakter) yalnızca komşusuyla AYNI ANDA durduysa katılır
        (aynı kutunun parçası). Örnek: sessize alınmamış tek bir kare, durmuş hâldeki karakterin tamamını
        peşinden sürüklüyor, 2-4 megapiksellik boş okumalar yapılıyordu."""
        differs, perp, still = self._live_differs_low, self._live_perp, self._live_still
        if differs is None or perp is None or still is None or not seed.any() or self._live_noise > self.GROW_NOISE \
                or differs.shape != seed.shape or perp.shape != seed.shape or still.shape != seed.shape:
            return seed
        cand = differs & (still >= 1) & ~perp
        shy = None
        quiet = self._live_quiet(time.monotonic())
        if quiet is not None and quiet.shape == cand.shape and (cand & quiet).any():
            stop = still.astype(np.int16)
            lo, hi = int(stop[seed].min()), int(stop[seed].max())
            shy = cand & quiet & (stop >= lo - 1) & (stop <= hi + 2)
            cand = cand & ~quiet
        if not cand.any() and (shy is None or not shy.any()):
            return seed
        cur = seed.copy()
        base = int(seed.sum())
        for _ in range(64):
            nxt = cur | (_dilate(cur) & cand)
            if shy is not None:
                nxt |= shy & _beside_alike(cur, stop, 1)
            n = int(nxt.sum())
            if n == int(cur.sum()):
                break
            if n - base > self.GROW_TILES:
                return seed                       # çok büyüyor (sahne değişmiş): olduğu gibi
            cur = nxt
        return cur

    def _live_consume(self, tiles: np.ndarray | None) -> None:
        """Okunan karelerin şimdiki görüntüsü "son okunan" olur (None: hepsi); sonraki değişiklik buna göre ölçülür."""
        cur, ref = self._live_prev, self._live_ref
        if cur is None:
            return
        read_t = self._live_read_t
        if tiles is None or ref is None or ref.shape != cur.shape:
            self._live_ref = cur.astype(np.int16)
            if read_t is not None:
                read_t[:] = time.monotonic()
            return
        k = max(1, self.LIVE_TILE // self.LIVE_STEP)
        m = np.repeat(np.repeat(tiles, k, axis=0), k, axis=1)[:cur.shape[0], :cur.shape[1]]
        ref[m] = cur[m]
        if read_t is not None and read_t.shape == tiles.shape:
            read_t[tiles] = time.monotonic()

    def _spills(self, arr: np.ndarray, rect, b: Block, edge_x: int, side: int) -> int:
        """Öbeğin satırlarındaki yazı, okunan bölgenin kenarından (edge_x; side -1 sol, +1 sağ) dışarı doğru kaç piksel
        sürüyor? 0: sürmüyor (satır kesik değil). Zeminden belirgin açık piksellere bakılır (soluk gri yazı da
        sayılır). Dışarıdaki yazının satırı, öbeğin satırlarından biriyle aynı hizada olmalıdır: kutunun hemen
        yanındaki başka yazı ("Buy" sekmesi, fiyatlar) ya da simge kesik satır sayılmaz. Yazı, üç satır boyundan
        geniş ilk boşluğa kadar izlenir."""
        h, w = arr.shape[:2]
        lh = max(8.0, float(b.line_h))
        span = int(3 * lh)
        y0, y1 = max(0, int(b.y - rect[1])), min(h, int(b.y - rect[1] + b.h))
        if side < 0:
            ox0, ox1 = max(0, edge_x - span), edge_x
            ix0, ix1 = edge_x, min(w, edge_x + 2 * span)
        else:
            ox0, ox1 = edge_x, min(w, edge_x + span)
            ix0, ix1 = max(0, edge_x - 2 * span), edge_x
        if ox1 - ox0 < 4 or ix1 - ix0 < 4 or y1 - y0 < 4:
            return 0
        outer = arr[y0:y1, ox0:ox1, :3].max(axis=2)
        inner = arr[y0:y1, ix0:ix1, :3].max(axis=2)
        base = float(np.percentile(inner, 30))
        out_ink = outer > base + 35.0
        frac = float(out_ink.mean())
        if not 0.012 <= frac <= 0.6:
            return 0

        def runs(rows: np.ndarray) -> list[tuple[int, int]]:
            out, start = [], None
            for i, on in enumerate(rows):
                if on and start is None:
                    start = i
                elif not on and start is not None:
                    out.append((start, i))
                    start = None
            if start is not None:
                out.append((start, len(rows)))
            return [(a, z) for a, z in out if z - a >= max(3, int(0.3 * lh))]

        in_runs = runs((inner > base + 35.0).mean(axis=1) > 0.04)
        out_runs = runs(out_ink.mean(axis=1) > 0.04)
        tol = max(4.0, 0.3 * lh)
        rows = np.zeros(y1 - y0, dtype=bool)
        for a, z in out_runs:
            if any(abs(a - c) <= tol and abs(z - d) <= tol for c, d in in_runs):
                rows[a:z] = True
        if not rows.any():
            return 0
        # Hizalı satırlarda yazı nereye kadar sürüyor?
        far = arr[y0:y1, :edge_x, :3][:, ::-1] if side < 0 else arr[y0:y1, edge_x:, :3]
        cols = np.flatnonzero((far.max(axis=2)[rows] > base + 35.0).sum(axis=0) >= 2)
        if not cols.size or cols[0] > span:
            return 0
        gaps = np.flatnonzero(np.diff(cols) > span)
        return int(cols[gaps[0]] if gaps.size else cols[-1]) + 1

    @staticmethod
    def _supersede(read: list, box, blocks: list[Block], rect) -> list:
        """Yeni okunan bölgeyi (box: görüntü pikseli; blocks: orada okunan öbekler, ekran koordinatında) öncekilerin
        yanına koyar. Yeni bölgenin bütünüyle içinde kalan eski öbekler atılır (yeni okuma onları da gördü). Yeni
        bölgenin kestiği eski öbek bütün hâliyle kalır; yeni okumadaki parçası atılır. (Önceden eski öbeğin ortası
        yeni bölgedeyse atılıyordu: büyüyen bölge komşu paragrafı ortasından kesince onun yarısı kalıyordu.)"""
        bx0, by0 = box[0] + rect[0] - 2, box[1] + rect[1] - 2
        bx1, by1 = box[2] + rect[0] + 2, box[3] + rect[1] + 2
        fresh = list(blocks)
        out = []
        for old_box, old_blocks in read:
            kept = []
            for ob in old_blocks:
                if ob.x >= bx0 and ob.y >= by0 and ob.x + ob.w <= bx1 and ob.y + ob.h <= by1:
                    continue
                if ob.x < bx1 and ob.x + ob.w > bx0 and ob.y < by1 and ob.y + ob.h > by0:
                    fresh = [nb for nb in fresh if _block_overlap(nb, ob) <= 0.3]
                kept.append(ob)
            out.append((old_box, kept))
        out.append((box, fresh))
        return out

    def _live_regions(self, mask: np.ndarray, width: int, height: int, rect):
        """Değişen karelerden okunacak dikdörtgenler [(x0, y0, x1, y1)] (görüntü pikseli); çok ya da büyükse None.

        Önceden değişen satırlar ekranın eni boyunca okunuyordu ("şerit"). Satıcı ekranında soldaki karakter hep
        kıpırdadığı için ekranın hemen her satırı değişmiş sayılıyor, eşya kutusu her açıldığında tüm ekran (4K'da
        yarı çözünürlükte) okunuyordu: yavaş (kutu 1-2 sn geç çevriliyordu) ve bulanık (kalın
        sayılar yanlış). Artık yalnızca değişen yerin kutusu, tam çözünürlükte okunur."""
        tile = self.LIVE_TILE
        if not mask.any():
            return []
        boxes = self._tile_boxes(mask)
        # piksele çevir; her yandan bir kare pay (alttan iki: satırın aşağı uzanan harfleri)
        regions = [[max(0, (c0 - 1) * tile), max(0, (r0 - 1) * tile), min(width, (c1 + 1) * tile),
                    min(height, (r1 + 1) * tile)] for c0, r0, c1, r1 in boxes]
        # Yazısı değişen bir şeridin (paragrafın) tamamı okunsun. Yalnızca değişen karelerin üstündeki şerit: bölgenin
        # payına ya da köşesine değen, kendisi değişmemiş yazı (satıcının sözü) için bölge büyütülmez.
        touched = []
        for blk in self._live_blocks:
            if (blk["text"], tuple(blk["rect"])) in self._live_holding:
                continue        # yazısı yerinde duruyor: yanındaki değişiklik için baştan sona okunmaz (bkz. _held_at)
            r0, r1, c0, c1 = self._tile_box(rect, blk["rect"])
            if mask[r0:r1 + 1, c0:c1 + 1].any():
                touched.append(blk)
        for _ in range(8):
            grew = False
            for blk in touched:
                bx0, by0 = int(blk["rect"][0]) - rect[0], int(blk["rect"][1]) - rect[1]
                bx1, by1 = bx0 + int(blk["rect"][2]), by0 + int(blk["rect"][3])
                for reg in regions:
                    if bx0 < reg[2] and bx1 > reg[0] and by0 < reg[3] and by1 > reg[1]:
                        new = [max(0, min(reg[0], bx0 - 10)), max(0, min(reg[1], by0 - 10)),
                               min(width, max(reg[2], bx1 + 10)), min(height, max(reg[3], by1 + 10))]
                        if new != reg:
                            reg[:] = new
                            grew = True
            merged = _merge_boxes(regions)
            if not grew and len(merged) == len(regions):
                break
            regions = merged
        regions = _merge_boxes(regions)
        area = sum((x1 - x0) * (y1 - y0) for x0, y0, x1, y1 in regions)
        if len(regions) > self.REGION_MAX or area > 0.5 * width * height:
            return None
        return [tuple(r) for r in sorted(regions, key=lambda r: (r[1], r[0]))]

    def _uncovered(self, rect, tiles: np.ndarray, found: list[Block]) -> np.ndarray:
        """Karelerden, yanında (satırında) okunmuş bir yazı öbeği olmayanlar."""
        tile = self.LIVE_TILE
        out = tiles.copy()
        for r, c in zip(*np.nonzero(tiles)):
            tx, ty = rect[0] + int(c) * tile, rect[1] + int(r) * tile
            if any(b.x < tx + 3 * tile and b.x + b.w > tx - 2 * tile and b.y < ty + tile and b.y + b.h > ty
                   for b in found):
                out[r, c] = False
        return out

    # Üst üste N kez yazısız okunan yer, saatin bu kadar saniyelik bir sonraki dilimine kadar okuma başlatamaz (ilk
    # seferde susmaz: kapanan kutunun yeri de bir kez yazısız okunur). Süre herkes için aynı anda biter: yazısız
    # yerin (karakterin) kareleri tek tek değil, topluca bir kez yoklanır.
    MUTE_S = (0.0, 0.0, 2.0, 6.0, 20.0)

    MUTE_NEAR = 4           # yazı olayının bu kadar kare yakınındaki yazısız kare sayılmaz (kutunun resmi, boşluğu)
    TEXT_MEMORY_S = 30.0    # bir karede bu kadar süre önce yazı vardıysa orası hâlâ "yazı çıkan yer"dir

    def _live_account(self, rect, mask: np.ndarray, found: list[Block], full: bool, raw: int = -1,
                      only: np.ndarray | None = None) -> None:
        """Okunan yerde yazı var mıydı? Yazısı olmayan yer (kıpırdayan karakter, ışıltı, yanıp sönen çerçeve) üst
        üste okundukça giderek daha uzun süre (MUTE_S) okuma BAŞLATAMAZ ve sahne sayılır (bkz. _barren); bir komşusu
        okunurken bölgenin içinde yine okunur. Yazı okunan karenin sayacı sıfırlanır.

        Yazı olayının yakınındaki yazısız kareler sayılmaz: değişen karelerin içinde şimdi yazı okunduysa ya da son
        yarım dakikada şerit vardıysa (kutu açıldı, kapandı), oradan MUTE_NEAR kare uzağa kadar. Kutunun resmi, kenar
        boşluğu, kapanan kutunun yeri böylece susmaz: bir sonraki kutunun yazısı oraya gelebilir. Değişmemiş bir
        yazının (satıcının adı) yakınında durmadan değişen şey (FPS sayacı) bundan yararlanamaz.

        raw: okumada OCR'ın verdiği satır sayısı (ayıklanmadan önce; bilinmiyorsa -1). Hiç satır çıkmayan büyükçe bir
        yer (duran karakter, resim) ilk seferde sahne sayılır.
        only: yalnızca bu kareler sayılır (hep kıpırdayan yerin okumasında: o sırada değişmekte olan kutu sayılmaz).

        Örnek (satıcı ekranı): "yeni yazı çıkmayan okuma" okunan yerin TAMAMI için sayılıyordu.
        Kutusu çevrilmiş dururken soldaki karakter yüzünden o yer birkaç kez daha okununca kutunun yeri de
        susturuluyor, sonraki eşyanın kutusu 2,5-4,4 sn çevrilmiyordu; sessizlik de geniş bir değişiklikle
        bozulduğu için (karakterin her hareketi) karakter hiç susmuyordu: 150 okumanın 73'ü yazısızdı."""
        q, counts = self._live_quiet_until, self._live_empty
        if q is None or counts is None or q.shape != mask.shape or counts.shape != mask.shape:
            return
        if full:
            counts[:] = 0                         # sahne değişti: öğrenilenler geçersiz
            q[:] = 0.0
            return
        tile, (ny, nx) = self.LIVE_TILE, mask.shape
        pad = tile // 2
        cover = np.zeros_like(mask)
        for b in found:
            c0, c1 = max(0, int((b.x - rect[0] - pad) // tile)), min(nx - 1, int((b.x + b.w - rect[0] + pad) // tile))
            r0, r1 = max(0, int((b.y - rect[1] - pad) // tile)), min(ny - 1, int((b.y + b.h - rect[1] + pad) // tile))
            if r1 >= r0 and c1 >= c0:
                cover[r0:r1 + 1, c0:c1 + 1] = True
        now = time.monotonic()
        near = cover & mask
        seen = self._live_text_seen
        if seen is not None and seen.shape == mask.shape:
            near |= mask & (seen > 0.0) & (now - seen <= self.TEXT_MEMORY_S)
        for _ in range(self.MUTE_NEAR):
            near = _dilate(near)
        hit = mask & cover
        counts[hit] = 0
        q[hit] = 0.0
        barren = mask & ~near
        if only is not None and only.shape == mask.shape:
            barren &= only
        if not barren.any():
            return
        step = 2 if raw == 0 and int(mask.sum()) >= self.BARREN_BIG else 1
        n = np.minimum(counts[barren], 250) + step
        counts[barren] = n
        table = np.asarray(self.MUTE_S)
        span = table[np.minimum(n, len(table) - 1)]
        # (bir sonraki dilim başı; yarım dilimden yakınsa ondan sonraki: süre yarım ile bir buçuk dilim arasıdır)
        safe = np.maximum(span, 1e-6)
        until = (np.floor(now / safe) + 1.0) * safe
        until = np.where(until - now < 0.5 * safe, until + safe, until)
        q[barren] = np.maximum(q[barren], np.where(span > 0, until, 0.0))
        if (n >= self.EMPTY_MUTE).any():
            self._stats["susturulan"] += 1

    BARREN = 2              # üst üste bu kadar kez yazısız okunan kare sahne sayılır
    BARREN_BIG = 12         # hiç yazı çıkmayan okumada en az bu kadar kare varsa ilk seferde sahne sayılır

    def _barren(self) -> np.ndarray | None:
        """Yazısız olduğu öğrenilmiş kareler (bkz. _live_account)."""
        counts = self._live_empty
        return None if counts is None else counts >= self.BARREN

    def _live_quiet(self, now: float) -> np.ndarray | None:
        """Şu an okunmayacak (az önce yazısız okunmuş, parlayıp sönen) kareler."""
        q = self._live_quiet_until
        if q is None or self._live_pending is None or q.shape != self._live_pending.shape:
            return None
        return q > now

    TAIL_RUN = 3            # yeni satırın susmamış yerinde, yan yana en az bu kadar karesi görülmeli
    TAIL_S = 2.0            # bu kadar süre önce okunmuş yazının yanında beliren yazı, onun devamı olabilir

    def _live_row_tail(self, pending: np.ndarray, quiet: np.ndarray) -> np.ndarray:
        """Susturulmuş karelerden, yanında yeni beliren bir yazı satırı olup kendisinde de yeni yazı belirenler.

        Hep kıpırdayan sahnenin boş okunmuş yeri susar. Yeni altyazının bir ucu oraya denk gelirse yalnızca susmamış
        kareleri okunuyor, cümle ucundan kesik çevriliyordu ("... under the stone", "bridge." yok). Satırın en az
        TAIL_RUN karesi susmamış olmalı ya da yanında az önce yazı okunmuş olmalı (harf harf çıkan yazı kare kare
        ilerler): tek başına parlayan yer sessizliği bozamaz."""
        text, new = self._live_pending_text, self._live_pending_new
        if text is None or new is None or text.shape != pending.shape or new.shape != pending.shape:
            return np.zeros_like(pending)
        new = pending & text & new
        if not (new & quiet).any():
            return np.zeros_like(pending)
        row, seen = _wide_runs(new & ~quiet, self.TAIL_RUN), self._live_text_seen
        if seen is not None and seen.shape == row.shape:
            row |= (seen > 0.0) & (time.monotonic() - seen <= self.TAIL_S)
        return _along_row(row, new & quiet)

    def _tile_box(self, rect, r) -> tuple[int, int, int, int]:
        """Ekran dikdörtgeninin değişiklik karelerindeki yeri: (satır0, satır1, sütun0, sütun1), dahil."""
        t = self.LIVE_TILE
        x, y, w, h = r
        return (max(0, int(y - rect[1]) // t), max(0, int(y + h - 1 - rect[1]) // t),
                max(0, int(x - rect[0]) // t), max(0, int(x + w - 1 - rect[0]) // t))

    def _live_read(self, rect, arr: np.ndarray, mask: np.ndarray, recheck: bool = False,
                   expect_text: bool = False, retry_tiles: np.ndarray | None = None, hot: bool = False,
                   why: str = "", gentle: bool = False, minor: bool = False, settled: bool = False,
                   flux: bool = False, also: np.ndarray | None = None) -> None:
        """flux: okunan yer hâlâ değişiyordu (bekleme süresi dolduğu için olduğu gibi okundu); yazı çıkmaması orada
        yazı olmadığını göstermez, susturma hesabına girmez.
        also: bu okumaya katılan, sırası gelmiş "bir kez daha oku"nun kareleri (bkz. _recheck_yields):
        mask'in içindedir; okuma bitince o yoklama yapılmış sayılır. Orada ayrıca "yazı bekleniyor" denmez: eski
        yazısı gitmiş yer "okunamayan yazı" sayılıp yeniden denenmesin (ayrı yapılan yoklama da öyle yapmaz)."""
        started = time.monotonic()
        t_read = time.perf_counter()      # (okumanın süresi ince saatle: günlük, rapor ve kayıt için)
        no_recheck = recheck or settled   # durulmuş okunan yer şeridin ardından bir kez daha okunmaz
        second0 = self._stats["ikinci okuma"]
        if settled:
            self._stats["durulmuş okuma"] += 1
        self._live_wait_t = 0.0
        if self._live_wait_since is not None and self._live_wait_since.shape == mask.shape:
            self._live_wait_since[mask] = 0.0
            self._live_wait_tick[mask] = 0.0
        height, width = arr.shape[:2]
        # Hangi karelerde yazı pikselleri değişti? (Şeridin kalkıp kalkmayacağına bununla karar verilir.)
        text_tiles = (np.zeros_like(mask) if recheck or self._live_pending_text is None
                      else self._live_pending_text.copy())
        # Yeni beyaz yazı belirdiği hâlde okunamazsa (karmaşık zemindeki altyazı) beyaz yazı okumasıyla bir daha
        # bakılır, yine olmazsa az sonra bir kez daha okunur: önceden okunamayan altyazı hiç çevrilmeden kalıyordu.
        # Yeniden okumada (recheck) okunan yerin tamamında yazı beklenir.
        expect_tiles = np.zeros_like(mask)
        if recheck:
            expect_tiles = mask.copy()
        elif self._live_pending_new is not None and self._live_pending_new.shape == mask.shape:
            expect_tiles = self._live_pending_new & mask
        dual_tiles = expect_tiles
        barren = self._barren()
        if barren is not None and barren.shape == mask.shape:
            dual_tiles = dual_tiles & ~barren     # yazısız olduğu öğrenilmiş yerde ikinci (beyaz yazı) okuma yapılmaz
        # İkinci (beyaz yazı) okuma karmaşık, kıpırdayan zemindeki yazı içindir (sahnenin üstündeki altyazı). Durgun
        # arayüzde (eşya kutusu, menü) ilk okuma yazıyı zaten okur. Bir kayıtta 150 okumanın 99'unda ikinci okuma
        # yapılmış (62'sinde bölgenin tamamı), süreyi ikiye katlamış, fiyat etiketlerinden "soo 0" gibi çöpler
        # üretmişti. Artık yalnızca hep/sık kıpırdayan karelerin yakınında yapılır.
        scene = np.zeros_like(mask)
        for part in (self._live_perp, self._live_heat_slow):
            if part is not None and part.shape == mask.shape:
                scene |= part if part.dtype == bool else part > self.LIVE_CALM
        scene = _dilate(scene)
        # (Durgun zeminde yalnızca uzunca bir sıra karede birden beliren beyaz yazı, yani bir altyazı satırı, ikinci
        # okumayı hak eder: sabit ama karmaşık bir resmin üstündeki yazı. Çerçevesi yanan hücre, simge hak etmez.)
        dual_tiles = dual_tiles & (scene | _wide_runs(dual_tiles, self.DUAL_CALM_RUN))
        wheat = self._live_white_heat
        if not recheck and wheat is not None and wheat.shape == mask.shape:
            # Az önce sık sık parlayıp sönen yerde (ateş, kılıcın ışığı, solarak değişen altyazı) ikinci okuma hemen
            # yapılmaz: orası durulunca yeniden okunur (aşağıdaki yeniden deneme).
            dual_tiles = dual_tiles & (wheat <= 0.5)
        if minor:
            # tek tük kareler (ışıltı, sayaç) bir kez okunur; orada gerçekten yazı belirdiyse (kısa altyazı)
            # aşağıdaki yeniden deneme beyaz yazı okumasıyla bir daha bakar
            dual_tiles = np.zeros_like(mask)
        full = self._live_full or float(mask.mean()) > 0.4
        regions = None if full else self._live_regions(mask, width, height, rect)
        if (recheck or hot) and regions is None:
            # Yeniden okuma ve hep kıpırdayan yerlerin seyrek okuması tüm ekran okumasına dönüşmez: satıcı ekranında
            # simgeler "okunamayan yazı" sayılıp, soldaki karakter de hep kıpırdadığı için sık sık boşuna tüm ekran
            # okunuyor, sonraki gerçek okuma (eşya kutusu) 1 sn gecikiyordu.
            self._live_why += f"{why}: tüm ekran gerekirdi, okunmadı"
            return
        if regions is None and not self._live_full and gentle and started < self._live_full_next:
            self._live_why += f"{why}: tüm ekran gerekiyor, sırası gelmedi"
            return   # durgun yerdeki değişiklik tüm ekranı gerektiriyor ama az önce tüm ekran okundu: biraz sonra
        self._live_why += f"okundu: {why}"
        self._live_full = False
        if also is not None and also.shape == mask.shape and not recheck:
            # Bu okumaya katılan "bir kez daha oku" yapılmış sayılır (sırası gelmiş olanlar)
            left = []
            for t, m in self._live_recheck:
                if t <= started and m.shape == also.shape:
                    m = m & ~also
                    if not m.any():
                        continue
                left.append((t, m))
            self._live_recheck = left
            if self._live_retry_tiles is not None and self._live_retry_tiles.shape == also.shape:
                self._live_retry_tiles &= ~also
            self._live_recheck_t = self._live_yield_t = 0.0
            self._stats["asıl okumaya katılan yoklama"] += 1
        if regions is None:
            full, regions = True, [(0, 0, width, height)]
        if full:
            self._live_pending[:] = False
            self._live_pending_text[:] = False
            if self._live_pending_new is not None:
                self._live_pending_new[:] = False
            self._live_last_full = started
        else:
            self._live_pending &= ~mask
            self._live_pending_text &= ~mask
            if self._live_pending_new is not None and self._live_pending_new.shape == mask.shape:
                self._live_pending_new &= ~mask
        found: list[Block] = []
        tile = self.LIVE_TILE
        raw_lines = [-1]                  # okumada OCR'ın verdiği satır sayısı (ayıklanmadan önce)

        def read_region(x0: int, y0: int, x1: int, y1: int,
                        round_no: int = 0) -> tuple[list[Block], tuple[int, int, int, int]]:
            """Bölgeyi okur: (alınan öbekler, bölgenin büyütülmüş hâli). Bölgenin kestiği satır alınmaz; bölge o yana
            büyütülür (çağıran, büyümüş bölgeyi baştan okur)."""
            crop = np.ascontiguousarray(arr[y0:y1, x0:x1])
            reg = (rect[0] + x0, rect[1] + y0, x1 - x0, y1 - y0)
            expect = []
            for r, c in zip(*np.nonzero(dual_tiles)):
                tx0, tx1 = max(int(c) * tile, x0), min((int(c) + 1) * tile, x1)
                ty0, ty1 = max(int(r) * tile, y0), min((int(r) + 1) * tile, y1)
                if ty1 > ty0 and tx1 > tx0:
                    expect.append((tx0 - x0, ty0 - y0, tx1 - x0, ty1 - y0))
            trace = [] if self.cfg.get("screen.debug_dump") else None
            c0, c1 = max(0, x0 // tile), min(mask.shape[1], -(-x1 // tile))
            r0, r1 = max(0, y0 // tile), min(mask.shape[0], -(-y1 // tile))
            calm = not full and not scene[r0:r1, c0:c1].any()     # durgun arayüz: ikinci okuma yalnızca gerekirse
            blocks = self._ocr_blocks(reg, crop.tobytes(), x1 - x0, y1 - y0, allow_upscale=False, calm=calm,
                                      expect_text=expect_text or recheck or bool(expect), expect=expect, trace=trace)
            raw_lines[0] += self._ocr_raw
            if trace is not None:
                self._dump_read(reg, crop, blocks, trace, recheck, started, why)
            self._live_history.append((started, reg, [(normalize_for_compare(b.text), (b.x, b.y, b.w, b.h))
                                                      for b in blocks]))
            out = []
            grow = [x0, y0, x1, y1]
            cut_rows: list[tuple[Block, int]] = []     # bölgenin üstten/alttan kestiği öbekler (yön: -1 üst, +1 alt)

            def changed(b: Block) -> bool:
                """Öbek değişen karelerin üstünde mi? Bölge yalnızca değişen yazının devamı için büyür: kenarında
                kalan DEĞİŞMEMİŞ komşu yazı (satıcının adı, sözü, sekme başlıkları) için değil. Örnek:
                açılan kutunun bölgesi komşu yazılara değdikçe büyüyüp üç-dört okumada tüm ekrana varıyordu
                (3008x1348 → 1561 → 1792 → 3840x2160; her biri 0,4-1,4 sn)."""
                if self._held_at(b.x, b.y, b.w, b.h) is not None:
                    return False                  # yerinde duran yazının parçası: bölge onun için büyümez
                r0, r1, c0, c1 = self._tile_box(rect, (b.x, b.y, b.w, b.h))
                return bool(mask[r0:r1 + 1, c0:c1 + 1].any())
            for b in blocks:   # bölgenin kenarına değen yazı yarım okunmuştur (değişmemiş komşu satır): alma
                lh = max(8.0, float(b.line_h))
                top_cut = y0 > 0 and b.y - reg[1] < 3
                bottom_cut = y1 < height and reg[1] + reg[3] - (b.y + b.h) < 3
                edge_cut = top_cut or bottom_cut
                fresh = full or changed(b)
                if edge_cut:
                    if fresh:
                        cut_rows.append((b, -1 if top_cut else 1))
                    if b.h <= 1.7 * lh or not fresh:
                        continue                  # kenara dayanan tek satır: değişmemiş komşu satır
                    # Kenara dayanan çok satırlı öbek: paragrafın bir kısmı bölgenin içinde, devamı dışında. Bölge o
                    # yana uzar (yandan da kesikse aşağıda o yana): önceden öbek sessizce atılıyor, içindeki yeni
                    # satır (paragrafın son satırı) hiç çevrilmiyordu.
                    if top_cut:
                        grow[1] = min(grow[1], max(0, y0 - int(6 * lh)))
                    if bottom_cut:
                        grow[3] = max(grow[3], min(height, y1 + int(6 * lh)))
                # Yandan kesilmiş satır: kenara değiyor ya da kenara yakın ve hemen dışında yazı sürüyor (OCR kesik
                # sözcüğün kırıntısını atar, kalan yazı kenardan 10-40 piksel içeride başlar: önceden yalnızca
                # 3 pikselden yakına bakıldığı için "Movement Speed by 10%…" tam sanılıp çevriliyordu). Bölge o
                # yana, yazının sürdüğü yere kadar büyütülüp baştan okunur. Yazının nereye kadar sürdüğü
                # anlaşılamıyorsa (açık zemin) adım adım, son denemede ekranın kenarına kadar.
                left_gap, right_gap = b.x - reg[0], reg[0] + reg[2] - (b.x + b.w)
                step = max(4 * tile, int(12 * lh)) * (2 ** round_no)
                cut = False
                if x0 > 0 and left_gap < 2.5 * lh:
                    reach = self._spills(arr, rect, b, x0, -1)
                    if reach or left_gap < 3:
                        cut = True
                        if fresh:
                            far = max(2 * tile, reach + int(2 * lh)) if reach else step
                            grow[0] = min(grow[0], 0 if round_no >= 2 else max(0, x0 - far))
                if x1 < width and right_gap < 2.5 * lh:
                    reach = self._spills(arr, rect, b, x1, 1)
                    if reach or right_gap < 3:
                        cut = True
                        if fresh:
                            far = max(2 * tile, reach + int(2 * lh)) if reach else step
                            grow[2] = max(grow[2], width if round_no >= 2 else min(width, x1 + far))
                if cut or edge_cut:
                    continue
                out.append(b)
                if not fresh:
                    continue                      # değişmemiş yazı: bölgeyi büyütmez
                # Bölgenin üst ya da alt kenarına çok yakın başlayan/biten cümle, bölgenin dışında kalan satırlarıyla
                # birlikte bir paragrafın parçası olabilir: bölge o yana uzatılır. Önceden eşya açıklamasının
                # yalnızca son satırları ("weapons and armor.") çevriliyor, tamamı 1-4 sn sonra geliyordu.
                words = (b.text or "").split()
                first = next((ch for ch in (b.text or "") if ch.isalpha()), "")
                # (küçük harfle başlayan öbek bir cümlenin devamıdır: "over 10s." tek başına çevrilmesin)
                if y0 > 0 and b.y - (rect[1] + y0) < 1.5 * lh and (len(words) >= 3 or first.islower()):
                    grow[1] = min(grow[1], max(0, y0 - int(6 * lh)))
                if y1 < height and (rect[1] + y1) - (b.y + b.h) < 1.5 * lh and len(words) >= 3:
                    grow[3] = max(grow[3], min(height, y1 + int(6 * lh)))
            for cb, side in cut_rows:
                # Kesilen satır, alınan bir öbeğin hemen üstünde/altında ve aynı hizadaysa aynı paragraftır: bölge o
                # yana uzar. Önceden paragrafın bölgede kalan son satırı ("over 10s.") tek başına çevriliyordu.
                clh = max(8.0, float(cb.line_h))
                for b in out:
                    lh = max(8.0, float(b.line_h))
                    if not 0.75 <= clh / lh <= 1.33 or abs(b.x - cb.x) > 2.0 * lh:
                        continue
                    gap = (b.y - (cb.y + cb.h)) if side < 0 else (cb.y - (b.y + b.h))
                    if -0.3 * lh <= gap <= 1.2 * lh:
                        if side < 0:
                            grow[1] = min(grow[1], max(0, y0 - int(6 * lh)))
                        else:
                            grow[3] = max(grow[3], min(height, y1 + int(6 * lh)))
                        break
            return out, (grow[0], grow[1], grow[2], grow[3])

        read: list[tuple[tuple, list[Block]]] = []
        queue = [tuple(box) for box in regions]
        raw_lines[0] = 0
        for round_no in range(4):
            bigger = []
            for box in queue:
                blocks, grown = read_region(*box, round_no=round_no)
                if grown != box and not full and round_no < 3:
                    bigger.append(grown)          # büyümüş bölge baştan okunur: satırlar tek parça gelsin
                else:
                    read = self._supersede(read, box, blocks, rect)
            if not bigger:
                break
            self._stats["uzatma"] += len(bigger)
            queue = [tuple(box) for box in _merge_boxes(bigger)]
        regions = [box for box, _blocks in read]
        if not full:
            # Okunan bölgelerin tamamen içinde kalan kareler de okunmuş sayılır (az sonra bir daha okunmasınlar)
            covered = mask.copy()
            for x0, y0, x1, y1 in regions:
                c0, r0 = -(-x0 // tile), -(-y0 // tile)
                c1, r1 = (x1 // tile if x1 < width else mask.shape[1]), (y1 // tile if y1 < height else mask.shape[0])
                if r1 > r0 and c1 > c0:
                    covered[r0:r1, c0:c1] = True
            self._live_pending &= ~covered
            self._live_pending_text &= ~covered
            if self._live_pending_new is not None and self._live_pending_new.shape == covered.shape:
                self._live_pending_new &= ~covered
            self._live_consume(covered)
        else:
            self._live_consume(None)
        for _box, blocks in read:
            found.extend(blocks)
        found.sort(key=lambda b: (round(b.y), b.x))
        for nb in found:
            # Az önce gösterilen altyazının devamı eklenmiş ve yeniden okunurken başı düşmüşse tamamlanır
            grown = self._grown_from(nb.text, started, (nb.x, nb.y, nb.w, nb.h))
            if grown is not None and grown[2] != nb.text:
                nb.text = grown[2]
                self._stats["tamamlanan baş"] += 1
        q = self._live_quiet_until
        if hot and q is not None and q.shape == mask.shape:
            # hep kıpırdayan yerde yazı yok (satıcının karakteri, ağaçlar): birkaç saniye yeniden okunmaz. Yalnızca
            # gerçekten hep kıpırdayan kareler: eşyalar arasında gezinirken sık değişen açıklama kutusunun yeri, kutu
            # değişirken okununca sessize alınıyor, yeni açıklama 3 sn okunmuyordu.
            heat = self._live_heat
            steady = mask & (heat >= self.LIVE_STEADY) if heat is not None and heat.shape == mask.shape else mask
            q[self._uncovered(rect, steady, found)] = time.monotonic() + self.LIVE_QUIET_HOT
        counts = self._live_empty
        if counts is None or counts.shape != mask.shape:
            counts = self._live_empty = np.zeros(mask.shape, np.uint8)
        if retry_tiles is not None and q is not None and q.shape == mask.shape:
            # Yeniden denemede de yazı çıkmadı: orası yazı değil, parlayıp sönen bir şey (kılıcın ucu, fener ışığı).
            # Birkaç saniye okunmaz; yeni bir yazı geniş bir yeri birden değiştirince sessizlik hemen biter
            # (_live_mark_changes). Önceden diyalog sahnesinde okumaların çoğu kılıcın ucuna gidiyordu.
            empty = self._uncovered(rect, retry_tiles & mask, found)
            q[empty] = time.monotonic() + self.LIVE_QUIET
            counts[empty] = np.minimum(counts[empty], 250) + 1
        if not recheck and not flux:
            # (Yeni beyaz piksel belirdiği hâlde hiçbir şey okunamadıysa orası karmaşık zemindeki altyazı olabilir:
            # "hiç satır çıkmadı, sahnedir" denmez, yeniden denenir. Hep kıpırdayan yerin okumasında yalnızca
            # gerçekten hep kıpırdayan kareler sayılır: gezinilirken o an değişmekte olan kutunun yeri susmasın.)
            heat, only = self._live_heat, None
            if hot and heat is not None and heat.shape == mask.shape and counts.shape == mask.shape:
                only = (heat >= self.LIVE_STEADY) | (counts >= 1)   # (daha önce durgunken de yazısız okunmuş olanlar)
            self._live_account(rect, mask, found, full, raw=-1 if expect_tiles.any() else raw_lines[0], only=only)
        if expect_tiles.any() and not recheck:
            missing = self._uncovered(rect, expect_tiles, found)
            wheat = self._live_white_heat
            if q is not None and q.shape == missing.shape and wheat is not None and wheat.shape == missing.shape:
                # sık parlayıp sönen yer, yeniden denenene kadar her bakışta yeniden okunmasın
                flick = missing & (wheat >= 0.3)
                q[flick] = np.maximum(q[flick], time.monotonic() + self.LIVE_RETRY + 0.2)
            rows = np.flatnonzero(missing.any(axis=1))
            # Yalnızca bir yerde toplu duran okunamayan yazı (altyazı) yeniden denenir; ekrana dağılmış simgeler değil.
            # Durulmuş ve durgun zemindeki yer yeniden denenmez (aynı görüntü aynı sonucu verir: kapanan kutunun
            # altından çıkan simgeler her seferinde boşuna iki kez daha okunuyordu); kıpırdayan sahnenin üstündeki
            # yazıda zemin değiştiği için ikinci deneme işe yarar.
            if counts.shape == missing.shape:
                missing = missing & (counts < 2)   # iki kez üst üste yazısız okunan yer yeniden denenmez
                rows = np.flatnonzero(missing.any(axis=1))
            if rows.size and rows[-1] - rows[0] < 6 and time.monotonic() >= self._live_retry_next and not settled:
                # (en çok saniyede bir: ateş, ışık gibi parlayıp sönen yerler oyunu boşuna yormasın)
                self._live_recheck.append((time.monotonic() + self.LIVE_RETRY, missing))
                if self._live_retry_tiles is None or self._live_retry_tiles.shape != missing.shape:
                    self._live_retry_tiles = missing.copy()
                else:
                    self._live_retry_tiles |= missing
                self._live_retry_next = time.monotonic() + 1.0
                self._stats["yeniden deneme"] += 1
        took = time.monotonic() - started
        took_ms = int((time.perf_counter() - t_read) * 1000)
        now = time.monotonic()
        if self._rec is not None:
            def read_note() -> dict:
                rows, cols = np.nonzero(mask)
                return dict(
                    neden=why, ms=took_ms, tum=bool(full), yeniden=bool(recheck), sicak=bool(hot),
                    tek_tuk=bool(minor), durulmus=bool(settled), akis=bool(flux), kare=int(mask.sum()),
                    kutu=[int(rows.min()), int(cols.min()), int(rows.max()), int(cols.max())] if rows.size else [],
                    bolge=[[int(v) for v in box] for box in regions[:12]], satir=int(raw_lines[0]),
                    ikinci=int(self._stats["ikinci okuma"] - second0), beklenen=int(expect_tiles.sum()),
                    obek=[[kayit.clip(b.text), int(b.x), int(b.y), int(b.w), int(b.h)] for b in found[:40]],
                    obek_sayisi=len(found))
            self._rec_note("oku", read_note)
        self._stats["tüm ekran" if full else "şerit"] += 1
        self._stats["okuma ms"] += took_ms
        self._stats["en uzun ms"] = max(self._stats["en uzun ms"], took_ms)
        # Kendi şeridimiz ekran görüntüsüne girdiyse (pencere gizlenemediyse) onu yeni yazı sanma
        own = [(normalize_for_compare(b.get("translation", "")), normalize_for_compare(b.get("text", "")))
               for b in self._live_blocks]
        if own:
            kept_found = []
            for b in found:
                n = normalize_for_compare(b.text)
                # Çevirisi İngilizcesine çok benzeyen yazıda (ad, kısa söz) okunan İngilizcenin kendisidir, şerit değil.
                # İngilizcesine de çok benzeyen okunuş da şerit sayılmaz: satıcının adı bir kez bozuk okunup ("Reginald
                # I I Reggie" Malone") neredeyse aynı çevrilince doğru okunuşu hep "kendi şeridi" sayılıp atılıyordu
                # (1 dakikada 20 kez), bozuk okunuş ekranda kaldı.
                if any(o and n != src and similarity(n, o) >= 0.9 and similarity(n, o) > similarity(n, src)
                       and similarity(n, src) < 0.85 for o, src in own):
                    self._stats["kendi şeridi"] += 1
                    self._own_strip_seen(started)
                    continue
                kept_found.append(b)
            found = kept_found
        if full:   # tüm ekran okunduysa (kamera dönüyor, sahne değişti) sonraki tüm ekran okumasına daha çok ara:
            # oyun takılmasın. Küçük bir yerin (açılan eşya kutusu) okunması bu kadar beklemez: önceden tüm ekran
            # okumasından hemen sonra açılan kutu 1 sn bekliyordu.
            self._live_full_next = now + max(1.0, 2.5 * took)
            self._live_ocr_next = now + max(0.15, 0.5 * took)
            self._live_text_next = now + max(0.05, 0.3 * took)
        else:
            # yazı değişikliği (beyaz yazı belirdi/kalktı) hemen ardından da okunabilir; durgun yerdeki başka
            # değişiklikler (kıpırdayan çerçeve, simge) okuma süresi kadar bekler (işlemcinin yarısından fazlası gitmez)
            self._live_ocr_next = now + max(0.1, took)
            self._live_text_next = now + max(0.03, 0.25 * took)

        def in_bands(b: dict) -> bool:
            cx = b["rect"][0] + b["rect"][2] / 2 - rect[0]
            cy = b["rect"][1] + b["rect"][3] / 2 - rect[1]
            return any(x0 <= cx < x1 and y0 <= cy < y1 for x0, y0, x1, y1 in regions)

        def text_changed_at(b: dict) -> bool:
            r0, r1, c0, c1 = self._tile_box(rect, b["rect"])
            return bool(text_tiles[r0:r1 + 1, c0:c1 + 1].any())
        old_in = [b for b in self._live_blocks if in_bands(b)]
        current = [b for b in self._live_blocks if not in_bands(b)]
        known = self._known()             # kırıntı ve bozuk yankı kuralları için sözcük listesi (yoksa None)
        kept: dict[int, dict] = {}        # eski şerit (sırası) → yeni hâli
        replace: dict[int, list[int]] = {}   # daha iyi okunan yeni öbek (todo sırası) → yerine geçeceği eskiler
        displaced: set[int] = set()       # yerine başka bir yazı gelen eski şeritler
        todo: list[Block] = []
        moved = False
        same_idx: set[int] = set()        # bu okumada aynı okunan eski şeritler (bkz. _live_hold)
        piece_idx: set[int] = set()       # bu okumada yalnızca bir parçası okunan eski şeritler
        doubtful: list[Block] = []        # bozuk parçayla okunmuş yeni cümleler (bkz. _doubtful)
        holes = set() if recheck else self._row_holes(found)   # ortası okunamamış satırın parçaları
        hole_wait: list[Block] = []
        k_thumb = max(1, self.LIVE_TILE // self.LIVE_STEP)
        scene_now = self._scene_tiles(mask.shape, self.HOLD_SCENE)
        still_cache: dict[int, bool] = {}

        def still(i: int) -> bool:
            """Eski şeridin yazısı ekranda piksel piksel yerinde mi (izine göre, okunan karede)? Öyleyse farklı
            çıkan okunuş OCR'ın oynamasıdır: bir kayıtta aynı altyazı art arda "…another good
            'un.", "…good un.", "You now. Know? I actually…" okundu (her okumada bölge ve ikinci okuma başka). "Aynı
            okundu" koşulu tutmadığı için yazı hiç "duran yazı" olamıyor, saniyede iki kez yeniden okunuyordu."""
            if i not in still_cache:
                still_cache[i] = self._text_intact(old_in[i], scene_now, k_thumb)[0]
            return still_cache[i]

        def keep(i: int) -> None:
            ob = dict(old_in[i])
            ob["miss"] = 0
            kept[i] = ob

        # Eski bir şerit, şimdi ayrı ayrı okunan birkaç yazının birleşik (yanlış) okunuşuysa: diyalog seçenekleri
        # açılırken üst üste binip tek paragraf okunmuş, ilk seçenek "I'd like" diye ikiye bölünmüştü. Ayrı okunanlar
        # (sözcükleri birlikte eskisinden az değilse) hemen onun yerine geçer.
        # Yalnızca kayda değer parçalar (en az iki sözcük, eskisinin en az ~1/7'si): kalın sayı okunamayınca ayrı
        # kalan "additional" gibi kırıntı paragrafı bölmez (şerit paragrafla kırıntı arasında gidip geliyordu).
        def substantial(text: str, old_text: str) -> bool:
            n = len((text or "").split())
            return n >= 2 and n >= 0.15 * len((old_text or "").split())

        children: dict[int, list[int]] = {}
        for k, nb in enumerate(found):
            norm = normalize_for_compare(nb.text)
            if any(self._same_block(norm, nb, ob) for ob in old_in):
                continue
            for i, ob in enumerate(old_in):
                if self._same_place(nb, ob) and self._overlap_ratio(norm, normalize_for_compare(ob["text"])) >= 0.7 \
                        and substantial(nb.text, ob["text"]):
                    children.setdefault(i, []).append(k)
        def separate(ks: list[int]) -> bool:
            """Parçalar ayrı yazılar mı (seçenekler: her biri cümle sonuyla biter ya da büyük harfle başlar)? Aynı
            paragrafın bölünmüş okunuşu ("..., which" | "deals an additional...") ayrı sayılmaz."""
            parts = sorted((found[k] for k in ks), key=lambda b: (b.y, b.x))
            for j in range(len(parts) - 1):
                at, bt = (parts[j].text or "").rstrip(), (parts[j + 1].text or "").lstrip()
                if at[-1:] not in ".!?:…\"”'’)" and bt[:1].islower():
                    return False
            return True

        split_old = {i for i, ks in children.items() if len(ks) >= 2 and separate(ks)
                     and sum(text_score(found[k].text) for k in ks) >= text_score(old_in[i]["text"]) - 0.5}
        for nb in found:
            held = self._held_at(nb.x, nb.y, nb.w, nb.h)
            if held is not None and "text" not in held:
                # Çevirisi beklenen, izi yerinde duran yazının içinden okunan parça ya da onun bir başka okunuşu:
                # ayrıca çeviriye gitmez. Beklenen çeviri gelince şeridi konur.
                held["seen"] = started
                if not self._supersedes(nb, held):
                    self._stats["bekleyen yazının parçası"] += 1
                    continue
                # Beklenen okunuş bozuktu, bu okunuş sözlüğe göre belirgin daha düzgün: beklenenin çevirisi
                # gelince gösterilmez (bkz. _live_translated), yerine bu çevrilir.
                self._mark_superseded(held, started)
                held = None
            if held is not None:
                # Yerinde duran (pikselleri değişmemiş, okunuşu kesin) bir yazının içinden okunan parça ya da onun bir
                # başka okunuşu: yeni bir şey değil. Şerit olduğu gibi kalır.
                i = next((j for j, ob in enumerate(old_in) if ob is held), None)
                if i is not None and i not in kept:
                    keep(i)
                self._stats["duran yazının parçası"] += 1
                continue
            norm = normalize_for_compare(nb.text)
            busy = self._inflight_key(norm, nb) in self._live_inflight   # çevirisi zaten bekleniyor
            if not busy and self._live_waiting and self._pending_is_better(nb, started):
                # Aynı yerin sözlüğe göre daha düzgün okunuşunun çevirisi bekleniyor: bu bozuk okunuş ayrıca
                # çeviriye gitmez (gelip doğrusunun yerine geçmesin).
                self._stats["bekleyenin bozuk okunuşu"] += 1
                continue
            if busy and self._live_waiting:
                key = self._inflight_key(norm, nb)
                for wb in self._live_waiting:     # beklerken bir daha okundu: izi tazelenir
                    if wb["key"] == key:
                        wb["sig"] = self._signature(rect, (nb.x, nb.y, nb.w, nb.h)) or wb["sig"]
                        wb["seen"] = started
            same_place = [i for i, ob in enumerate(old_in) if self._same_place(nb, ob)]
            match = next((i for i in same_place if i not in kept and self._same_block(norm, nb, old_in[i])), None)
            if match is None:
                match = next((i for i, ob in enumerate(old_in) if i not in kept and self._same_block(norm, nb, ob)),
                             None)
            if match is not None:
                keep(match)
                ob = kept[match]
                if self._merge_reading_into(nb, ob):
                    norm = normalize_for_compare(nb.text)      # yeni okunuş gösterilenle sözcük sözcük birleşti
                    busy = self._inflight_key(norm, nb) in self._live_inflight
                new_rect = (int(round(nb.x)), int(round(nb.y)), int(round(nb.w)), int(round(nb.h)))
                grown = self._grown(nb.text, ob["text"])
                # Yalnızca başına tek kısa sözcük eklenmiş okunuş "uzamış yazı" değildir (bkz. _head_growth):
                # şerit o sözcüğü de örtecek kadar büyür, çevirisi olduğu gibi kalır.
                head = self._head_growth(nb.text, ob["text"]) if grown else None
                head_kept = head is not None and not self._head_counts(head, nb, ob, known)
                grown = grown and not head_kept
                gained = not grown and _gained_numbers(nb.text, ob["text"])
                fix = not grown and not gained and head is None and self._later_reading_wins(nb, ob, started)
                renumbered = not (grown or gained or fix) and self._number_changed(nb, ob, k_thumb)
                if norm == normalize_for_compare(ob["text"]) or _letters_only(nb.text) == _letters_only(ob["text"]):
                    # (Yalnızca noktalaması başka okunuş da aynı okunuştur: bir kayıtta aynı altyazı
                    # "…good 'un." / "…good un." okunuyor, şerit hiç "bir kez daha aynı okundu" sayılmıyordu.)
                    if started - float(ob.get("born", started)) >= self.FIX_AFTER_S:
                        ob["sure"] = True             # sonradan bir kez daha aynı okundu: okunuş doğru
                    ob.pop("cand", None)              # (araya giren başka okunuş tek seferlikti)
                    ob.pop("head", None)
                    same_idx.add(match)
                    # Aynı yazı: kaydıysa şerit de kayar. Yazı ekranda piksel piksel yerindeyse (izi bozulmadıysa)
                    # kaymamıştır: OCR'ın kutusu okumadan okumaya birkaç piksel oynar (ilk satırın tepesi 1752 / 1766),
                    # bir kayıtta duran altyazının şeridi her okumada yeniden çizilip titriyordu.
                    # Kutusu yazısından çok uzun gelen (yeri güvenilmez) okunuş da, yazı yerindeyse, şeridi
                    # oynatmaz. Örnek: "I need to head out." seçeneği bir kez 76 piksel yukarıda,
                    # 48 piksel boyunda okundu (yazısı 25); şeridi yarım saniye iki seçeneğin arasında durdu, asıl
                    # yazı açıkta kaldı.
                    # Kıpırdayan parlak zeminde yazının izi tutmaz ("yerinde" denemez), kutu ise okumadan
                    # okumaya oynar: bir kayıtta duran altyazının sol ucu 1065 / 1056 / 1054, eni
                    # 1714-1726 okundu; şerit 3 saniyede dört kez yeniden kuruldu. Aynı yazının kutusu satır boyunun
                    # onda üçünden az oynadıysa şerit oynamaz (imleçle kayan kutu daha büyük adımlarla kayar).
                    # Kutunun tek bir kenarı daha çok oynar: duran altyazının
                    # sol ucu 1064 / 1038 / 1064, başka birinin 1072 / 1041 okundu (sağ uç yerinde), bir üçüncüsünün
                    # alt kenarı 18 piksel uzadı; şeritler yarım saniyede bir yeniden kuruldu. Bkz. _box_jitter.
                    lh = float(ob.get("line_h") or nb.line_h or 1.0)
                    stays, far = self._keeps_place(new_rect, ob["rect"], lh, nb.shaky)
                    if self._box_jitter(new_rect, ob["rect"], lh):
                        if max(abs(a - b) for a, b in zip(new_rect, ob["rect"])) > 4:
                            self._stats["oynayan kutu"] += 1
                        new_rect = tuple(ob["rect"])
                    elif stays and still(match):
                        new_rect = tuple(ob["rect"])
                        self._stats["yeri güvenilmez okunuş"] += far
                elif grown or head_kept:
                    new_rect = _union_rect(ob["rect"], new_rect)   # eksik okunan satır da geldi: şerit büyür
                elif still(match):
                    new_rect = tuple(ob["rect"])      # pikseller aynı: başka okunuş şeridi yerinden oynatmaz
                elif _rect_overlap(ob["rect"], new_rect) >= 0.5 \
                        and not _shifted(ob["rect"], new_rect, float(ob.get("line_h") or nb.line_h or 1.0)):
                    # Aynı yerde yarım ya da kırıntılı okunuş: şerit olduğu gibi kalır (önceden ikinci satırı eksik
                    # okununca şerit tek satıra iniyor, "human kind." gibi alttaki satır açıkta kalıyordu). Aynı boyda
                    # okunduysa yazı kaymıştır (imleçle kayan açıklama kutusu): şerit de kayar ("Satın Al uy" gibi
                    # yazının ucu açıkta kalmasın).
                    new_rect = tuple(ob["rect"])
                if max(abs(a - b) for a, b in zip(new_rect, ob["rect"])) > 4:
                    ob["rect"], ob["line_h"], moved = new_rect, float(nb.line_h), True
                ob["sig"] = self._signature(rect, ob["rect"]) or ob.get("sig")   # yazının izi tazelenir
                if (grown or gained or fix or renumbered) and norm not in self._live_skipped and not busy:
                    # Bu kez daha eksiksiz okundu (ör. paragrafın son satırı "you." da geldi, okunamayan kalın sayı
                    # "15%" geldi): çevirisi eksik kalmasın. Yalnızca artınca: kısa okunuşa dönüp şerit gidip gelmez.
                    # Ya da yazı belirirken alınmış ilk okunuşun yerine sonraki okunuş (bkz. _later_reading_wins),
                    # ya da yazının içindeki sayı değişti (bkz. _number_changed).
                    replace[len(todo)] = [match]
                    todo.append(nb)
                    if fix:
                        self._stats["düzeltilen okunuş"] += 1
                        self._live_tiebreak[norm] = started
                        self._dump_flag(started)
                    if renumbered:
                        self._stats["değişen sayı"] += 1
                continue
            nb_rect = (nb.x, nb.y, nb.w, nb.h)
            if any(i in kept and _rect_overlap(old_in[i]["rect"], nb_rect) >= 0.8
                   and (_area(old_in[i]["rect"]) >= 3 * _area(nb_rect)
                        or self._overlap_ratio(norm, normalize_for_compare(old_in[i]["text"])) >= 0.8)
                   for i in same_place):
                continue     # yerinde duran (az önce yeniden okunan) bir paragrafın içindeki parça: ayrı şerit olmaz
            others = [i for i in same_place if i not in kept or i in split_old]
            variants = [i for i in others
                        if self._overlap_ratio(norm, normalize_for_compare(old_in[i]["text"])) >= 0.7
                        or (self._garbled_variant(nb, old_in[i], known) and not self._sig_gone(old_in[i]))]
            if len(variants) == 1 and variants[0] in split_old:
                keep(variants[0])                # yerine geçecekler çevrilene kadar eskisi durur
                if norm not in self._live_skipped and not busy \
                        and substantial(nb.text, old_in[variants[0]]["text"]):
                    replace[len(todo)] = list(variants)
                    todo.append(nb)
                continue
            if variants:
                # Aynı yerdeki aynı yazı, yalnızca farklı okundu (önünden geçen ışık, yarım okuma, yazı uzuyor):
                # daha düzgün okunmadıysa eski çeviri kalır; daha düzgünse çevrilip yerine geçer. Birkaç parçaya
                # bölünmüş okunuşun yerine tek parça okunuş (sözcükleri azalmadıysa) geçer: açıklama, kalın sayının
                # ("10%") yerinden ikiye bölünmüş kalmasın.
                old_score = sum(text_score(old_in[i]["text"]) for i in variants)
                score = text_score(nb.text)
                if score >= old_score - 1.0 and _different_text(nb.text, [old_in[i]["text"] for i in variants]):
                    # Benzer ama başka bir yazı (aynı yerde açılan başka eşyanın açıklaması): eskisi kalkar
                    self._stats["benzer başka yazı"] += 1
                    displaced.update(variants)
                    if norm not in self._live_skipped and not busy:
                        todo.append(nb)
                    continue
                for i in variants:
                    keep(i)
                if len(variants) == 1 and self._needless_fix(nb, kept[variants[0]]):
                    continue                      # yalnızca kenardaki işaret düzeldi: çeviri olduğu gibi kalır
                better = score > old_score + 1.0 or (len(variants) >= 2 and score >= old_score - 0.5) or (
                    len(variants) == 1 and _gained_numbers(nb.text, old_in[variants[0]]["text"]))
                # (kept: şeridin bu okumadan sonra kalan hâli; bekletilen okunuş adayı onda saklanır)
                fix = not better and (
                    self._later_reading_wins(nb, kept[variants[0]], started) if len(variants) == 1
                    else self._later_reading_wins_all(nb, [kept[i] for i in variants], started))
                if (better or fix) and norm not in self._live_skipped and not busy:
                    replace[len(todo)] = variants
                    todo.append(nb)
                    if fix:
                        self._stats["düzeltilen okunuş"] += 1
                        self._live_tiebreak[norm] = started
                        self._dump_flag(started)
                continue
            echoes = [i for i in others if self._garbled_echo(nb, old_in[i], known)] if known is not None else []
            if echoes:
                # Gösterilen yazının içinden, bozuk parçalarla okunmuş kırıntı: yeni yazı değil. Şerit kalır.
                for i in echoes:
                    if i not in kept:
                        keep(i)
                self._stats["bozuk yankı"] += 1
                self._dump_flag(started)
                continue
            if (why in self.SCRAP_WHY and scrap_text(nb.text, known)) or scrap_only(nb.text, known):
                # Yazı belirmediği hâlde (durgun yerdeki değişiklik, kıpırdayan sahne) okunan kısa kırıntı
                # sahnedeki desendir: çevrilmez, oradaki şeridi de yerinden etmez.
                # Hiçbir sağlam parçası olmayan kısa kırıntı ("vrat0i", "T;ooo @") yazı belirirken yapılan
                # okumada da çevrilmez (bkz. scrap_only).
                self._stats["atılan kırıntı"] += 1
                continue
            if corner_scrap(nb.text, (nb.x, nb.y, nb.w, nb.h), nb.line_h, self._front_screen or rect):
                self._stats["köşe kırıntısı"] += 1
                continue
            pieces = [i for i in others if self._piece_of_shown(nb, old_in[i]) and not self._sig_gone(old_in[i])]
            if pieces:
                # Gösterilen yazının yalnızca bir parçası okundu, yazının izi ise yerinde: geri kalanı o an
                # okunamamıştır (önünden ışık geçti). Şerit kalır, parça çevrilmez; o yer az sonra bir daha okunur.
                # Aynı parça art arda PIECE_HOLDS kezden çok tek başına okunursa (izi olmayan yazı: kalkıp
                # kalkmadığı bilinemez) ekrandaki yazı gerçekten o olmuştur: yeni yazı sayılır.
                key = _letters_only(nb.text)
                counts = [old_in[i]["piece"][1] if (old_in[i].get("piece") or ("", 0))[0] == key else 0
                          for i in pieces]
                if min(counts) < self.PIECE_HOLDS:
                    again = np.zeros_like(mask)
                    for i, n in zip(pieces, counts):
                        if i not in kept:
                            keep(i)
                        kept[i]["piece"] = (key, n + 1)
                        piece_idx.add(i)
                        r0, r1, c0, c1 = self._tile_box(rect, old_in[i]["rect"])
                        again[r0:r1 + 1, c0:c1 + 1] = True
                    self._live_recheck.append((time.monotonic() + self.LIVE_RECHECK, again))
                    self._stats["gösterilenin parçası"] += 1
                    self._dump_flag(started)
                    continue
            if self._covered_rest(nb, [old_in[i] for i in others], started):
                # Az önce burada duran yazının yalnızca başı görünüyor, gerisi açılan bir kutunun altında
                # kaldı: yarım cümle çevrilmez. Eski şerit kalkar (kutunun üstünü örtmesin); kutu kapanınca yazının
                # tamamı yeniden okunur, çevirisi bellekten gelir.
                displaced.update(others)
                self._stats["kapanan yazının başı"] += 1
                self._dump_flag(started)
                continue
            if id(nb) in holes and self._hole_wait(nb, started):
                hole_wait.append(nb)          # ortası okunamamış satırın parçası: çevrilmez, hemen yeniden okunur
                continue
            displaced.update(others)          # başka bir yazı geldi (diyalog ilerledi)
            if norm not in self._live_skipped and not busy:
                todo.append(nb)
                if not recheck and self._doubtful(nb.text, known):
                    doubtful.append(nb)
        if hole_wait:
            again = np.zeros_like(mask)
            for nb in hole_wait:
                r0, r1, c0, c1 = self._tile_box(rect, (nb.x, nb.y, nb.w, nb.h))
                again[r0:r1 + 1, c0:c1 + 1] = True
            self._live_recheck.append((time.monotonic() + self.DOUBT_RECHECK, again))
            self._stats["delikli satır"] += 1
            self._dump_flag(started)
        if doubtful and started >= self._live_doubt_next:
            # Yeni cümle bozuk parçayla okundu (önünden ışık geçiyordu): çevirisi gelip şeridi konduktan
            # sonraki olağan yoklama beklenmez, o yer hemen bir daha okunur. Düzgünü okunursa bozuk okunuşun çevirisi
            # hiç gösterilmez (bkz. _pending_is_better, _supersedes). Örnek: "That's the one. Says
            # he's… I don't understand…" altyazısı "t's the one… nderstand…" okundu; çevirisi 0,44 sn sonra geldi,
            # o yer ancak 1,2 sn sonra yeniden okundu: bozuk okunuşun çevirisi 1,2 sn ekranda kaldı.
            again = np.zeros_like(mask)
            for nb in doubtful:
                r0, r1, c0, c1 = self._tile_box(rect, (nb.x, nb.y, nb.w, nb.h))
                again[r0:r1 + 1, c0:c1 + 1] = True
            self._live_recheck.append((time.monotonic() + self.DOUBT_RECHECK, again))
            self._live_doubt_next = started + self.DOUBT_EVERY
            self._stats["bozuk okunuş yoklaması"] += 1
        removed = 0
        for i, ob in enumerate(old_in):
            if i in kept:
                continue
            if i in displaced:
                removed += 1                 # yerine başka yazı geldi
                continue
            ratio = self._sig_ratio(ob)
            if ratio is not None and self._sig_shaky(ob, time.monotonic()):
                ratio = None                 # kıpırdayan zeminde soluk yazının izi kanıt değil
            if ratio is not None and ratio >= self.LIVE_SIG_STAY:
                kept[i] = dict(ob)           # yazının izi yerinde: OCR okuyamadı diye şerit kalkmaz
                continue
            if ratio is not None and not any(_rect_overlap(ob["rect"], (nb.x, nb.y, nb.w, nb.h)) >= 0.3
                                             for nb in found):
                # İzin önemli kısmı gitmiş ve okuma orada hiçbir yazı bulmadı: yazı kalkmış. Örnek:
                # kapanan kutunun düğmesiyle yanındaki fiyatın birlikte okunmuş şeridi ("400@ SPC Satın Al"),
                # fiyat yerinde durduğu için izinin yarısı kalınca 1,4 sn eşyaların üstünde asılı kaldı.
                removed += 1
                continue
            misses = int(ob.get("miss", 0)) + 1
            if text_changed_at(ob) or misses >= 2:
                removed += 1                 # yazı değişti/kalktı ya da iki kez üst üste okunamadı
                continue
            kept[i] = dict(ob, miss=misses)  # bir kez okunamadı: hemen kaldırma (titremesin)
            if ratio is None and not any(_rect_overlap(ob["rect"], (nb.x, nb.y, nb.w, nb.h)) >= 0.3 for nb in found):
                # İzi olmayan (ya da izi güvenilmeyen) şeridin yerinde bu okuma HİÇBİR yazı bulamadı: büyük
                # olasılıkla yazı gitti. İkinci okuma rastgele bir zamana bırakılmaz, az sonra yapılır; o da
                # bulamazsa şerit kalkar (yukarıdaki kural). Yerinde bozuk da olsa bir yazı okunduysa eskisi gibi.
                self._verify_request(rect, ob["rect"])
        # Bu okumada aynı okunan ya da ekranda piksel piksel yerinde duran şeritler "görüldü": tutma süreleri baştan
        # başlar. Okuma yeni hiçbir şey bulmadıysa çevrelerindeki değişiklik yazı değilmiş (arkadaki sahne, vurgu):
        # bir kez böyle doğrulanan yazı "duran yazı"dır (bkz. _live_hold).
        for i, ob in kept.items():
            if i not in piece_idx:
                ob.pop("piece", None)        # parça sayımı yalnızca ART ARDA aynı parça okunursa sürer
            if i in same_idx or still(i):
                ob["seen"] = started
                if not todo:
                    ob["same"] = int(ob.get("same", 0)) + 1
        current = current + [kept[i] for i in sorted(kept)]
        budget = float(self.cfg.get("screen.ocr_max_pixels") or 1920 * 1080)
        if todo and not self._reader_on() and any((y1 - y0) * (x1 - x0) > budget for x0, y0, x1, y1 in regions):
            # küçültülerek okunan (tüm ekran ya da büyük bölge) yeni öbekler tam çözünürlükte bir daha okunur
            # (satır okuyucu model varsa gerekmez: o zaten tam çözünürlükten okur)
            todo = self._refine_blocks(rect, arr, todo)
        sigs = {normalize_for_compare(nb.text): self._signature(rect, (nb.x, nb.y, nb.w, nb.h)) for nb in todo}
        replace_objs = {j: [kept[i] for i in olds if i in kept] for j, olds in replace.items()}
        if self._rec is not None and (todo or removed or moved):
            self._rec_note("sonuc", lambda: dict(yeni=[kayit.clip(b.text) for b in todo[:20]], kalkan=int(removed),
                                                 kayan=bool(moved), arkada=bool(todo and self._live_async())))
        if todo and self._live_async():
            # Çeviri arka planda: ekran izlenmeye devam eder, sonuç gelince şerit konur (_live_translated)
            self._live_blocks = current
            if removed or moved:
                self._live_emit(rect, current, [])
            self._live_submit(rect, mask, todo, replace_objs, sigs, no_recheck, started)
            return
        if removed and todo:
            self._live_blocks = list(current)
            self._live_emit(rect, current, [])   # kaybolan yazının şeridi hemen kalksın
        added: list[dict] = []
        if todo:
            skipped: list[str] = []
            try:
                added = self._translate_blocks(todo, skipped)
            except Exception:
                self._live_blocks = list(current)
                self._live_pending |= mask   # çeviri olmadı (ör. internet): aynı yeri biraz sonra yeniden oku
                self._live_ocr_next = time.monotonic() + 2.0
                raise
            self._live_blocks = current
            added = self._live_finish(rect, mask, todo, added, skipped, replace_objs, sigs, no_recheck, started)
            if added:
                return
            current = self._live_blocks
        if removed or moved:
            self._live_blocks = current
            if not todo:
                self._live_emit(rect, current, [])
            return
        self._live_blocks = current

    REFINE_MAX = 4          # tüm ekran okumasından sonra tam çözünürlükte bir daha okunacak en çok öbek

    def _refine_blocks(self, rect, arr: np.ndarray, todo: list[Block]) -> list[Block]:
        """Küçültülerek okunmuş (4K'da tüm ekran) yeni öbekleri, çevrilmeden önce kendi yerlerinden tam çözünürlükte
        (gerekirse büyütülerek) bir daha okur. Açıklamaların içindeki kalın sayılar ("50%", "1") küçük görüntüde
        okunamıyor ya da "5096" okunuyordu; çeviride sayı eksik kalıyordu."""
        out, done = [], 0
        for b in todo:
            if done < self.REFINE_MAX and len((b.text or "").split()) >= 3:
                done += 1
                try:
                    b = self._refine(rect, arr, b)
                except Exception:
                    log.debug("Öbek yeniden okunamadı", exc_info=True)
            out.append(b)
        if done:
            self._stats["netleştirme"] += done
        return out

    def _refine(self, rect, arr: np.ndarray, b: Block) -> Block:
        h, w = arr.shape[:2]
        pad = max(6, int(b.line_h * 0.5))
        x0, y0 = max(0, int(b.x - rect[0]) - pad), max(0, int(b.y - rect[1]) - pad)
        x1, y1 = min(w, int(b.x - rect[0] + b.w) + pad), min(h, int(b.y - rect[1] + b.h) + pad)
        if x1 - x0 < 8 or y1 - y0 < 8:
            return b
        crop = np.ascontiguousarray(arr[y0:y1, x0:x1])
        sub = (rect[0] + x0, rect[1] + y0, x1 - x0, y1 - y0)
        found = [c for c in self._ocr_blocks(sub, crop.tobytes(), x1 - x0, y1 - y0, allow_upscale=False,
                                             expect_text=True) if plausible_text(c.text)]
        if not found:
            return b
        best = max(found, key=lambda c: _block_overlap(c, b))
        if _block_overlap(best, b) < 0.5 or text_score(best.text) + 0.5 < text_score(b.text) \
                or similarity(normalize_for_compare(best.text), normalize_for_compare(b.text)) < 0.6 \
                or best.y < b.y - 0.4 * max(1.0, b.line_h) \
                or best.y + best.h > b.y + b.h + 0.4 * max(1.0, b.line_h):
            return b                         # başka bir yazı, daha kötü okunuş ya da komşu satır karışmış: ilki kalır
        old_n, new_n = _numbers(b.text), _numbers(best.text)
        if old_n - new_n:
            # tam çözünürlükte de kalın sayı kaybolabiliyor ("by 15%" -> "by .", "Regenerates 1 Mod" ->
            # "Regenerates Mod"): ilk okumadaki sayıyı yitiren okunuş alınmaz
            return b
        if sum(new_n.values()) > sum(old_n.values()) or text_score(best.text) > text_score(b.text) + 0.5:
            return best                      # okunamayan sayı geldi ya da belirgin daha düzgün
        return b

    DUMP_KEEP = 70          # tanı kaydı: olağan okumalardan son bu kadarı,
    DUMP_KEEP_MARKED = 70   # kuşkulu okumalardan (dosya adı "_k" ile biter) son bu kadarı tutulur

    def _dump_read(self, band_rect, crop: np.ndarray, blocks: list[Block], trace: list, recheck: bool,
                   read_t: float | None = None, why: str = "") -> None:
        """Tanı kaydı (⚙ > "Tanı kaydı tut"): okunan ekran parçası (jpg) ve OCR'ın okuduğu satırlar, bulunan öbekler,
        ekrandaki şeritler (json) program klasöründeki 'tani' klasörüne. Yazıların neden bölündüğü buradan görülür.
        Saniyede en çok iki okuma (bir okumanın bütün şeritleri birlikte).

        Yer, incelenecek anlara (yarım okunan altyazılar) kalsın diye hiçbir şey okunmayan okuma kaydedilmez; KUŞKULU
        okumalar (bozuk ya da kırıntılı parça okunan, ya da sonradan işaretlenen: bkz. _dump_flag) ayrı sayılır ve
        adları "_k" ile biter: olağan okumaların son DUMP_KEEP'i, kuşkuluların son DUMP_KEEP_MARKED'ı tutulur
        (kuşkulular oturumun çoğunu kapsar)."""
        now = time.monotonic()
        if not blocks and why != "deneme" and not any(t.get("satirlar") for t in trace or ()):
            return                                # hiçbir şey okunmadı: kayıtta yer tutmaz
        known = self._known()
        marked = any(looks_garbled(b.text) or (known is not None and junk_words(b.text, known) > 0)
                     for b in blocks)
        if read_t is None or read_t != getattr(self, "_dump_read_t", None):
            if now < self._dump_next and not marked:
                return
            self._dump_next = now + 0.5
            self._dump_read_t = read_t
            self._dump_stems = []                 # bu okumanın (işaretsiz) dökümleri: sonradan işaretlenebilir
        try:
            import json

            from PIL import Image

            from .config import APP_DIR
            folder = APP_DIR / "tani"
            folder.mkdir(exist_ok=True)
            stamp = time.strftime("%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
            stem = stamp + ("_k" if marked else "")
            img = Image.fromarray(np.ascontiguousarray(crop[..., 2::-1]))
            img.save(folder / f"{stem}.jpg", quality=88)
            quiet = self._live_quiet(now)
            heat = self._live_heat
            info = {"zaman": time.strftime("%Y-%m-%d %H:%M:%S"), "alan": [int(v) for v in band_rect],
                    "yeniden_okuma": bool(recheck), "neden": why,
                    "sessiz_kare": int(quiet.sum()) if quiet is not None else 0,
                    "kipirdayan_kare": int((heat > 0.45).sum()) if heat is not None else 0,
                    # o sırada okunmayan yerler: kendi pencerelerimizin görünen kısımları (ekran pikseli)
                    "kendi_pencere": [list(r) for r in (getattr(self.grabber, "_own", None) or [])][:16],
                    "okumalar": trace,
                    "obekler": [[b.text, round(b.x), round(b.y), round(b.w), round(b.h), round(b.line_h, 1)]
                                for b in blocks],
                    "seritler": [[b.get("text", ""), b.get("translation", ""), list(b.get("rect", ()))]
                                 for b in self._live_blocks]}
            with open(folder / f"{stem}.json", "w", encoding="utf-8") as fh:
                json.dump(info, fh, ensure_ascii=False, indent=1)
            if not marked:
                self._dump_stems.append(stamp)
            # Eskiden yeniye: yazılma zamanına göre. Dosya adı yalnızca günün saatidir: ada göre sıralansa gece
            # yarısından sonra yazılan yeni kayıt "en eski" sayılıp silinir, dünün geç saatli kayıtları kalırdı.
            files = sorted((f for f in folder.glob("*.*") if f.suffix in (".jpg", ".json")),   # (kayit_*.bin hariç)
                           key=self._dump_age)
            plain = [f for f in files if not f.stem.endswith("_k")]
            kept = [f for f in files if f.stem.endswith("_k")]
            for old in plain[:-2 * self.DUMP_KEEP] + kept[:-2 * self.DUMP_KEEP_MARKED]:
                old.unlink()
        except Exception:
            log.debug("Tanı kaydı yazılamadı", exc_info=True)

    @staticmethod
    def _dump_age(path) -> tuple:
        """Tanı dökümlerinin sırası: önce yazılma zamanı, eşitse ad (aynı anda yazılanlar okuma sırasıyla)."""
        try:
            return (path.stat().st_mtime_ns, path.name)
        except OSError:
            return (0, path.name)

    def _dump_flag(self, read_t: float) -> None:
        """Bu okumanın tanı dökümlerini "kuşkulu" diye işaretler (adlarına "_k" eklenir; bkz. _dump_read):
        okunan yazı düzgün görünse de okumanın sonucu kuşkuluydu (gösterilen yazının bir parçası okundu, bozuk
        yankı, okunuş düzeltildi). Tanı kaydı kapalıysa ya da bu okumadan döküm yazılmadıysa bir şey yapmaz."""
        if read_t != getattr(self, "_dump_read_t", None):
            return
        stems, self._dump_stems = getattr(self, "_dump_stems", []), []
        if not stems:
            return
        try:
            from .config import APP_DIR
            folder = APP_DIR / "tani"
            for stem in stems:
                for ext in (".jpg", ".json"):
                    src = folder / f"{stem}{ext}"
                    if src.exists():
                        src.replace(folder / f"{stem}_k{ext}")
        except Exception:
            log.debug("Tanı kaydı işaretlenemedi", exc_info=True)

    @staticmethod
    def _inflight_key(norm: str, b) -> tuple:
        """Çevirisi beklenen yazının anahtarı: aynı yazı aynı yerde (başka yere kaydıysa yeniden istenir)."""
        if isinstance(b, dict):
            x, y, w, h = b["rect"]
        else:
            x, y, w, h = b.x, b.y, b.w, b.h
        return norm, int((x + w / 2) // 96), int((y + h / 2) // 96)

    def _live_submit(self, rect, mask, todo: list[Block], replace_objs: dict, sigs: dict, recheck: bool,
                     started: float) -> None:
        """Öbeklerin çevirisini arka plandaki iş parçacıklarına verir. Her öbeğin çevirisi gelir gelmez kuyruğa düşer
        ve şeridi konur: önceden bir okumadaki bütün öbekler (menüde onlarca) çevrilmeden hiçbiri gösterilmiyordu."""
        keys = [self._inflight_key(normalize_for_compare(b.text), b) for b in todo]
        self._live_inflight.update(keys)
        for key, b in zip(keys, todo):
            sig = sigs.get(normalize_for_compare(b.text))
            if sig is not None:               # çevirisi gelene dek yeniden yeniden okunmasın (bkz. _live_hold)
                self._live_waiting.append({"key": key, "sig": sig, "seen": started, "same": 0, "src": b.text,
                                           "rect": (b.x, b.y, b.w, b.h), "line_h": float(b.line_h)})
        ctx = {"gen": self._live_gen, "rect": rect, "mask": mask.copy(), "todo": todo, "replace": replace_objs,
               "sigs": sigs, "recheck": recheck, "started": started, "keys": keys, "errors": 0, "done": 0}

        def refined(i: int, fut) -> None:
            try:
                res = ("ok", fut.result())
            except BaseException as exc:   # çevrim içi çeviri gelmedi: modelin çevirisi kalır
                res = ("err", exc)
            self._q.put(("live_fix", ctx, (i, res)))

        def done(i: int, fut) -> None:
            final = True
            try:
                result, final = fut.result()
                res = ("ok", result)
            except BaseException as exc:   # iptal (program kapanıyor) ya da ağ hatası
                res = ("err", exc)
            self._q.put(("live_tr", ctx, (i, res, final)))

        def job(i: int, text: str):
            def ask_online() -> None:
                # Hızlı kip: yazı önbellekte yok, model çevirecek. Asıl (çevrim içi) çeviri de şimdi istenir: ikisi
                # aynı anda çalışır, çevrim içi çeviri modelin süresi kadar daha erken gelir.
                try:
                    again = self._refine_pool().submit(self._tr_refine, text)
                except RuntimeError as exc:    # program kapanıyor
                    self._q.put(("live_fix", ctx, (i, ("err", exc))))
                    return
                again.add_done_callback(lambda f: refined(i, f))
            return self._tr_live(text, ask_online)
        pool = self._pool()
        for i, b in enumerate(todo):
            try:
                fut = pool.submit(functools.partial(job, i), b.text)
            except RuntimeError as exc:    # program kapanıyor
                self._q.put(("live_tr", ctx, (i, ("err", exc), True)))
                continue
            fut.add_done_callback(lambda f, i=i: done(i, f))

    def _live_translated(self, ctx: dict, item) -> None:
        """Bir öbeğin çevirisi geldi (kendi iş parçacığında): yazı hâlâ ekrandaysa şeridi konur.
        item: (sıra, sonuç[, kesin mi]). Kesin olmayan çeviri hızlı kipte modelin çevirisidir: şeridi konur, çevrim
        içi çevirisi az sonra ayrıca gelir (bkz. _live_refined)."""
        i, res = item[0], item[1]
        final = bool(item[2]) if len(item) > 2 else True
        ctx["done"] += 1
        # Hızlı kipte bir yazının iki çevirisi yolda olabilir (modelinki ve çevrim içi). ctx["quick"][sıra]:
        #   yok       → henüz hiçbiri gelmedi
        #   "bitti"   → kesin çeviri geldi (ya da iş bitti): sonradan gelen yok sayılır
        #   "yok"     → çevrim içi çeviri modelinkinden önce "olmadı" diye döndü: modelinki kesin sayılır
        #   None      → modelinki geldi ama şerit olmadı;  sayı → modelinkiyle konan şeridin numarası
        #   "gitti"   → modelinki geldiğinde yazı ekrandan kalkmıştı
        quick = ctx.setdefault("quick", {})
        if not final:
            if quick.get(i) == "bitti":
                return                                    # çevrim içi çeviri daha önce geldi ve kondu
            if quick.get(i) == "yok":
                final = True                              # çevrim içi çeviri gelmeyecek: modelinki kesin
        if not final:
            # Çevrim içi çeviri gelene dek yazı "çevirisi bekleniyor" sayılır: şeridi konmazsa (model "çevrilecek
            # bir şey yok" dediyse) aynı yer yeniden okununca bir daha istenmesin.
            quick[i] = None
        else:
            quick[i] = "bitti"
            self._live_inflight.discard(ctx["keys"][i])
            if self._live_waiting:
                self._live_waiting = [wb for wb in self._live_waiting if wb["key"] != ctx["keys"][i]]
        if ctx["gen"] != self._live_gen or not self.live or self._live_wanted is False:
            return                                        # canlı çeviri bu arada kapandı/yeniden açıldı
        rect, mask, block = ctx["rect"], ctx["mask"], ctx["todo"][i]
        if res[0] == "err":
            ctx["errors"] += 1
            if self._live_pending is not None:   # çeviri olmadı (ör. internet): o yazının yeri biraz sonra yeniden
                r0, r1, c0, c1 = self._tile_box(rect, (block.x, block.y, block.w, block.h))
                if self._live_pending.shape == mask.shape:
                    self._live_pending[r0:r1 + 1, c0:c1 + 1] = True
            self._live_ocr_next = time.monotonic() + 2.0
            if ctx["errors"] == 1:
                log.warning("Şerit çevirisi olmadı: %s", res[1])
                self.on_status(f"Ekran okunamadı: {res[1]}", "error")
            self._rec_note("ceviri hatasi", lambda: {"y": kayit.clip(block.text)})
            return
        if self._live_superseded.get(ctx["keys"][i], -1.0) >= ctx["started"]:
            # Çeviri beklenirken aynı yer sözlüğe göre daha düzgün okundu ve o okunuş çeviriye gitti (bkz.
            # _supersedes): bozuk okunuşun çevirisi gösterilmez. Örnek: "HI' tew'sp stew's pretty good
            # too, onge you…" çeviriye gitmişti; 0,4 sn sonra doğrusu ("His stew's pretty good too, once you…")
            # okundu ama "çevirisi beklenen yazının başka okunuşu" diye yok sayıldı, ekrana "Merhaba, güveç de…" geldi.
            self._stats["eskimiş çeviri"] += 1
            self._rec_note("eskimis ceviri", lambda: {"y": kayit.clip(block.text), "yerine": True,
                                                      "ms": int((time.monotonic() - ctx["started"]) * 1000)})
            if not final:
                ctx["quick"][i] = "gitti"        # (çevrim içi çevirisi gelince de konmaz)
            else:
                self._live_superseded.pop(ctx["keys"][i], None)
            return
        if final and self._pending_covers(block, ctx["keys"][i]):
            # Çeviri beklenirken aynı yer daha EKSİKSİZ okundu ve o okunuş çeviriye gitti: parçanın çevirisi
            # gösterilmez, az sonra bütününki gelir. Örnek: altyazının iki satırı ilk okumada ayrı çıktı
            # ("…fix to what" | "alls you, he says."); çevirileri geldiğinde iki satırın birlikte okunuşu çoktan
            # çeviriye gitmişti. Parçalar 0,8 sn görünüp ("hepiniz hoş geldiniz, diyor.") yerlerini bütüne bıraktı:
            # gösterilen çeviri okunurken değişti.
            self._stats["eskimiş çeviri"] += 1
            self._rec_note("eskimis ceviri", lambda: {"y": kayit.clip(block.text), "butunu": True,
                                                      "ms": int((time.monotonic() - ctx["started"]) * 1000)})
            return
        if self._read_contradicts(block, ctx["started"]):
            self._stats["eskimiş çeviri"] += 1   # çeviri beklenirken o yer yeniden okundu, orada başka yazı vardı
            self._rec_note("eskimis ceviri", lambda: {"y": kayit.clip(block.text),
                                                      "ms": int((time.monotonic() - ctx["started"]) * 1000)})
            if not final:
                ctx["quick"][i] = "gitti"        # (çevrim içi çevirisi gelince de konmaz)
            return
        skipped: list[str] = []
        added = self._tr_filter([block], [res[1]], skipped)
        replace = {0: ctx["replace"][i]} if i in ctx["replace"] else {}
        if final:
            self._live_finish(rect, mask, [block], added, skipped, replace, ctx["sigs"], ctx["recheck"],
                              ctx["started"], arrived_late=True)
            return
        # Hızlı kip: modelin çevirisi. Şeridi konur; "çevrilecek bir şey yok" kararı modele bırakılmaz (skipped
        # yazılmaz), yan pencereye de asıl çeviri gelince yazılır.
        placed = self._live_finish(rect, mask, [block], added, [], replace, ctx["sigs"], ctx["recheck"],
                                   ctx["started"], arrived_late=True, quick=True)
        if placed:
            ctx["quick"][i] = placed[0]["id"]
            self._live_inflight.discard(ctx["keys"][i])   # şeridi var: yeniden okununca onunla eşleşir
            if self._live_waiting:
                self._live_waiting = [wb for wb in self._live_waiting if wb["key"] != ctx["keys"][i]]

    QUICK_MAX_S = 8.0       # hızlı kip: çevrim içi çevirisi bu kadar gelmeyen şerit modelin çevirisiyle kesinleşir

    def _live_refined(self, ctx: dict, item) -> None:
        """Hızlı kip: modelin çevirisiyle şeridi konmuş (ya da model "çevrilecek bir şey yok" dediği için konmamış)
        yazının çevrim içi çevirisi geldi ya da gelmedi (kendi iş parçacığında).

        Şerit ekrandaysa çevirisi değiştirilir (aynıysa dokunulmaz); çevrim içi motor "çevrilecek bir şey yok"
        diyorsa (ad, sayı, zaten Türkçe) şerit kalkar. Yazı yan pencereye ancak şimdi, asıl
        çevirisiyle yazılır: orada iki ayrı çeviri görünmesin. Çevrim içi çeviri gelmediyse modelinki kalır."""
        i, res = item[0], item[1]
        quick = ctx.setdefault("quick", {})
        if i not in quick:
            # Çevrim içi çeviri modelinkinden önce geldi (model uzun yazıda yavaş, bağlantı hızlı): doğrudan o
            # konur, modelinki gelince yok sayılır. Gelmediyse modelinki beklenir ve kesin sayılır.
            if res[0] == "ok":
                self._stats["hızlı: çevrim içi önce geldi"] += 1
                self._live_translated(ctx, (i, res, True))
            else:
                quick[i] = "yok"
                self._stats["hızlı: düzeltme gelmedi"] += 1
            return
        state = quick[i]
        if state in ("bitti", "yok"):
            return
        block = ctx["todo"][i]
        key = ctx["keys"][i]
        quick[i] = "bitti"
        self._live_inflight.discard(key)
        if self._live_waiting:
            self._live_waiting = [wb for wb in self._live_waiting if wb["key"] != key]
        owed = self._live_quick.pop(state, None) is not None if isinstance(state, int) else False
        if ctx["gen"] != self._live_gen or not self.live or self._live_wanted is False:
            return
        rect = ctx["rect"]
        took = int((time.monotonic() - ctx["started"]) * 1000)
        strip = next((b for b in self._live_blocks if b.get("id") == state), None) if isinstance(state, int) else None
        if res[0] != "ok":
            self._stats["hızlı: düzeltme gelmedi"] += 1
            self._rec_note("duzeltme gelmedi", lambda: {"y": kayit.clip(block.text), "ms": took})
            if strip is not None:
                final = {k: v for k, v in strip.items() if k != "quick"}
                self._live_blocks = [final if b is strip else b for b in self._live_blocks]
                if owed:
                    self._live_emit(rect, self._live_blocks, [final])
            elif state is None and self._live_pending is not None:
                # Ne modelin ne çevrim içi motorun çevirisi var: yazının yeri biraz sonra yeniden okunur (olağan
                # "çeviri olmadı" yolundaki gibi)
                r0, r1, c0, c1 = self._tile_box(rect, (block.x, block.y, block.w, block.h))
                if self._live_pending.shape == ctx["mask"].shape:
                    self._live_pending[r0:r1 + 1, c0:c1 + 1] = True
                self._live_ocr_next = time.monotonic() + 2.0
            return
        if state is None:
            # Modelin çevirisi şerit olmamıştı: asıl çeviri olağan yoldan konur (yazı hâlâ oradaysa)
            if not self._read_contradicts(block, ctx["started"]):
                skipped: list[str] = []
                added = self._tr_filter([block], [res[1]], skipped)
                replace = {0: ctx["replace"][i]} if i in ctx["replace"] else {}
                self._live_finish(rect, ctx["mask"], [block], added, skipped, replace, ctx["sigs"], ctx["recheck"],
                                  ctx["started"], arrived_late=True)
            return
        skipped = []
        kept = self._tr_filter([block], [res[1]], skipped)
        if strip is None:
            # Şerit bu arada kalktı (yazı gitti ya da yerine başkası geldi). Yan pencereye yazılmadıysa asıl
            # çevirisiyle yazılır: konuşmanın dökümünde eksik kalmasın.
            if owed and kept:
                self._live_emit(rect, self._live_blocks, [kept[0]])
            return
        if not kept:
            self._live_skipped.extend(skipped)            # çevrim içi motora göre çevrilecek bir şey yok
            self._live_blocks = [b for b in self._live_blocks if b is not strip]
            self._stats["hızlı: kalkan şerit"] += 1
            self._rec_note("duzeltme geldi", lambda: {"y": kayit.clip(block.text), "ms": took, "sonuc": "kalkti"})
            self._live_emit(rect, self._live_blocks, [])
            return
        changed = normalize_for_compare(kept[0]["translation"]) != normalize_for_compare(strip["translation"])
        final = {k: v for k, v in strip.items() if k != "quick"}
        if changed:
            final["translation"] = kept[0]["translation"]
        self._live_blocks = [final if b is strip else b for b in self._live_blocks]
        self._stats["hızlı: düzeltilen" if changed else "hızlı: aynı kalan"] += 1
        self._stats["düzeltme gecikmesi ms"] += took
        self._stats["düzeltme gelen"] += 1
        self._rec_note("duzeltme geldi", lambda: {"y": kayit.clip(block.text), "ms": took,
                                                  "sonuc": "degisti" if changed else "ayni"})
        if changed or owed:
            self._live_emit(rect, self._live_blocks, [final] if owed else [])

    def _live_quick_sweep(self, rect, now: float) -> None:
        """Hızlı kip: çevrim içi çevirisi hiç gelmeyen (iş parçacığı takıldı, program kapanırken iptal) şeritler
        modelin çevirisiyle kesinleşir ve yan pencereye yazılır."""
        late = [sid for sid, t in self._live_quick.items() if now - t > self.QUICK_MAX_S]
        if not late:
            return
        fresh = []
        for sid in late:
            self._live_quick.pop(sid, None)
            strip = next((b for b in self._live_blocks if b.get("id") == sid), None)
            if strip is not None:
                final = {k: v for k, v in strip.items() if k != "quick"}
                self._live_blocks = [final if b is strip else b for b in self._live_blocks]
                fresh.append(final)
        if fresh:
            self._live_emit(rect, self._live_blocks, fresh)

    def _pending_covers(self, block: Block, key) -> bool:
        """Bu yazının yerini ve yazısını kapsayan daha büyük bir okunuşun çevirisi bekleniyor mu (bu, onun parçası)?"""
        box = (block.x, block.y, block.w, block.h)
        norm = normalize_for_compare(block.text)
        for wb in self._live_waiting:
            src = wb.get("src")
            if wb["key"] == key or not src:
                continue
            if _area(wb["rect"]) >= 1.3 * _area(box) and _rect_overlap(wb["rect"], box) >= 0.8 \
                    and self._overlap_ratio(norm, normalize_for_compare(src)) >= 0.6:
                return True
        return False

    def _read_contradicts(self, block: Block, since: float) -> bool:
        """Çevirisi geç gelen yazının yeri, o okumadan sonra baştan sona yeniden okundu ve orada bu yazı yoktu mu?
        Örnek: imleç "Fire Stone"dan "Dull Steel Ring"e geçince eski açıklamanın geç gelen çevirisi yeni
        kutunun üstüne kondu (iz denetimi yakalamadı: iki kutunun yazısı aynı yükseklikte)."""
        norm = normalize_for_compare(block.text)
        box = (block.x, block.y, block.w, block.h)
        contradicted = False
        for t, band, found in self._live_history:
            # Okunan şerit yazıyı baştan sona kapsıyor mu (kenarda 2 piksel pay: "Gul Serum"un açıklaması y 1012-1086,
            # okunan şerit 832-1088'di; eski 3 piksellik iç pay yüzünden sayılmadı, kalkmış yazının geç gelen çevirisi
            # eşyaların üstünde 1,5 sn kaldı)
            if t <= since or not (band[1] - 2 <= block.y and block.y + block.h <= band[1] + band[3] + 2
                                  and band[0] - 2 <= block.x and block.x + block.w <= band[0] + band[2] + 2):
                continue
            if any(_rect_overlap(r, box) >= 0.3 and self._overlap_ratio(norm, txt) >= 0.6 for txt, r in found):
                return False                       # sonraki okuma da gördü: yazı yerinde
            contradicted = True
        return contradicted

    def _live_finish(self, rect, mask, todo: list[Block], added: list[dict], skipped: list[str], replace_objs: dict,
                     sigs: dict, recheck: bool, started: float, arrived_late: bool = False,
                     quick: bool = False) -> list[dict]:
        """Çevirisi gelen öbekleri şerit yapar: yerine geçtikleri eski okunuşlar ve altlarında kalan eski şeritler
        kalkar, az sonra bir kez daha okunmaları planlanır, ekrana gönderilir. quick: çeviri hızlı kipte modelden
        geldi (kesin değil): şerit konur ama yan pencereye asıl çevirisi gelince yazılır (bkz.
        _live_refined)."""
        self._live_skipped.extend(skipped)
        self._stats["çeviri"] += len(todo)
        if len(self._live_tiebreak) > 8:         # çevirisi gelmeyenler birikmesin
            self._live_tiebreak = {k_: t_ for k_, t_ in self._live_tiebreak.items() if started - t_ < 10.0}
        fixes = {normalize_for_compare(todo[j].text): 1 + max((int(o.get("fixes", 0)) for o in objs), default=0)
                 for j, objs in replace_objs.items() if j < len(todo)}
        for b in added:
            b["id"] = next(self._live_ids)
            b["sig"] = sigs.get(normalize_for_compare(b["text"]))
            # Okunuşun güvenilirliği (bkz. _later_reading_wins): durulmuş ya da şeridin ardından yapılan okumadan
            # geldiyse kesindir; yazı belirirken alındıysa sonraki okuma düzeltebilir.
            b["born"] = started
            b["fixes"] = fixes.get(normalize_for_compare(b["text"]), 0)
            # Öncekinin yerine yalnızca "sonraki okunuş" diye geçen okunuş (bkz. _later_reading_wins) da kesin
            # değildir: iki okunuş birbirini tutmadı, hangisinin doğru olduğunu üçüncüsü söyler. Kıpırdayan sahnenin
            # üstündeki altyazı okumadan okumaya başka çıkabiliyor (örnek: "You know? I actually…" / "You
            # now. Know? I actually…"); önceden yeniden okumada gelen bozuk okunuş "kesin" sayılıp doğru şeridin
            # yerinde kalıyordu. Daha eksiksiz okunuş (uzayan yazı, gelen sayı) böyle değildir: o zaten daha iyidir.
            tie = self._live_tiebreak.pop(normalize_for_compare(b["text"]), None) is not None
            b["sure"] = bool(recheck) and not (tie and b["fixes"] < self.FIX_MAX)
            b["seen"], b["same"] = started, 0       # en son ne zaman okundu, kaç kez aynı okundu (bkz. _live_hold)
            if quick:
                b["quick"] = True                   # çevirisi modelden: çevrim içi çevirisi bekleniyor
        if self._rec is not None:
            n_added = len(added)
            self._rec_note("ceviri geldi", lambda: dict(
                ms=int((time.monotonic() - started) * 1000), gec=bool(arrived_late), hizli=bool(quick),
                y=[kayit.clip(b.text) for b in todo[:20]], konacak=n_added, atlanan=len(skipped)))
        if arrived_late:   # çeviri beklenirken yazı ekrandan kalktıysa ya da yerine başkası geldiyse şerit konmaz
            added = [b for b in added if not self._sig_gone(b)]
        if not added:
            return []
        done = {normalize_for_compare(b["text"]) for b in added}
        gone = [o for j, objs in replace_objs.items() if normalize_for_compare(todo[j].text) in done for o in objs]
        # Yerine geçilen şerit numarasından bulunur: çeviri beklenirken o yer bir kez daha okunduysa şeridin sözlüğü
        # yenilenmiştir (bkz. _live_read: keep), nesne karşılaştırması tutmaz. Önceden öyleydi: düzeltme
        # olarak gelen okunuş, yerine geçeceği bozuk okunuşla karşılaştırılıp "daha iyi değil" diye atılıyordu
        # (bozuk okunuş çoğu kez daha çok sözcüklüdür), yanlış çeviri bir sonraki okumaya dek kalıyordu.
        gone_ids = {o["id"] for o in gone if o.get("id") is not None}
        current = [b for b in self._live_blocks
                   if not any(b is o for o in gone) and (b.get("id") is None or b["id"] not in gone_ids)]
        # Daha büyük bir şeridin içinde kalan küçük yeni şerit konmaz (paragrafın okunamayan sayıdan ayrı kalmış
        # kırıntısı: "additional" -> "ek olarak" paragrafın şeridini kaldırıyordu)
        added = [a for a in added
                 if not any(_area(b["rect"]) >= 3 * _area(a["rect"]) and _rect_overlap(b["rect"], a["rect"]) >= 0.8
                            for b in current)]
        # Ekranda değişmeyen yazının daha kötü (ya da aynı) okunuşu iyi şeridin yerine geçmez. Karmaşık zemindeki
        # altyazının bazen bozuk okunan hâli ("re the Pit audience", "tale-", "now.", "Skip") iyi şeridi kaldırıyor,
        # şerit okunuştan okunuşa değişip parçalanıyordu (Remnant 2, Mudtooth'un konuşması).
        worse = [a for a in added if self._worse_reading(a, current)]
        if worse:
            self._stats["kötü okunuş"] += len(worse)
            added = [a for a in added if all(a is not w for w in worse)]
        if not added:
            return []
        # Yeni şeridin altında kalan eski şerit (aynı yazının başka okunuşu, ör. "F QuickSlot RMB Inspect" ile
        # "Inspect") kalkar: iki şerit üst üste binmesin
        current = [b for b in current
                   if not any(_rect_overlap(b["rect"], a["rect"]) >= 0.4 or _same_text_nearby(b, a) for a in added)]
        current = current + added
        # yazı yavaşça belirirken yarım okunmuş olabilir: az sonra o yer bir kez daha okunsun
        recheck_mask = np.zeros_like(mask)
        for b in added:
            r0, r1, c0, c1 = self._tile_box(rect, b["rect"])
            recheck_mask[r0:r1 + 1, c0:c1 + 1] = True
        if not recheck:
            self._live_recheck.append((time.monotonic() + self.LIVE_RECHECK, recheck_mask))
            for b in added:
                self._verify_request(rect, b["rect"])      # bu yoklama düşmez (bkz. _verify_due)
        elif any(not b["sure"] for b in added):
            again = np.zeros_like(mask)          # düzeltme olarak gelen okunuş: bir kez daha okunup kesinleşsin
            for b in added:
                if not b["sure"]:
                    r0, r1, c0, c1 = self._tile_box(rect, b["rect"])
                    again[r0:r1 + 1, c0:c1 + 1] = True
            self._live_recheck.append((time.monotonic() + self.LIVE_RECHECK, again))
            self._stats["düzeltme yoklaması"] += 1
        self._live_blocks = current
        shown_at = time.monotonic()
        for b in added:
            self._note_shown(b["text"], b["rect"], shown_at)
        fresh = []
        for b in added:   # yan pencereye yalnızca yeni yazılar
            norm = normalize_for_compare(b["text"])
            if any(self._same_line(norm, old) for old in self._live_seen):
                continue
            self._live_seen.append(norm)
            if quick:
                self._live_quick[b["id"]] = time.monotonic()   # asıl çevirisi gelince yazılır
            else:
                fresh.append(b)
        self._stats["konan şerit"] += len(added)
        self._stats["şerit gecikmesi ms"] += int((time.monotonic() - started) * 1000) * len(added)
        if quick:
            self._stats["hızlı şerit"] += len(added)
            self._stats["hızlı şerit gecikmesi ms"] += int((time.monotonic() - started) * 1000) * len(added)
        self._live_emit(rect, current, fresh)
        return added

    def _log_stats(self) -> None:
        now = time.monotonic()
        if now - self._stats_t < 30.0:
            return
        st, self._stats = _ReadCounter(self._stats), collections.Counter()
        self._totals.update(st)               # performans raporu için birikimli sayaçlar
        span, self._stats_t = now - self._stats_t, now
        reads = st["şerit"] + st["tüm ekran"]
        hedged = getattr(self.translator, "hedged", 0)
        hedged = hedged if isinstance(hedged, int) else 0
        before, self._hedged_seen = getattr(self, "_hedged_seen", 0), hedged
        log.info("Canlı çeviri son %d sn: %d bakış (yakalama ort. %d ms, en uzun %d ms, işlemci ort. %d ms), "
                 "%d yeni kare, %d şerit + %d tüm ekran "
                 "okuma (ortalama %d ms, en uzun %d ms), %d çeviri isteği (ortalama %d ms, en uzun %d ms), "
                 "okumadan şeride ortalama %d ms, %d şerit anında kalktı, %d okunamayan yazı yeniden denendi, "
                 "%d öbek netleştirildi, %d şerit uzatıldı, %d kendi şeridi, %d durulma beklemesi, "
                 "%d kötü okunuş eski şeridi bozmadı, %d eskimiş geç çeviri konmadı, %d sayı boşluğu okundu "
                 "(%d sayı eklendi), model: %d satır (ortalama %d ms, %d önbellekten, %d düzeltme), "
                 "%d kez boşuna okunan yer susturuldu, %d yavaş çeviri isteği yinelendi, yakalama %s",
                 int(span),
                 st["bakış"], st["yakalama ms"] // max(1, st["bakış"]), st["en uzun yakalama ms"],
                 st["yakalama işlemci ms"] // max(1, st["bakış"]), st["kare"], st["şerit"], st["tüm ekran"],
                 st["okuma ms"] // max(1, reads), st["en uzun ms"], st["çeviri isteği"],
                 st["çeviri ms"] // max(1, st["çeviri isteği"]), st["en uzun çeviri ms"],
                 st["şerit gecikmesi ms"] // max(1, st["konan şerit"]), st["anında kalkan"], st["yeniden deneme"],
                 st["netleştirme"], st["uzatma"], st["kendi şeridi"], st["bekleme"], st["kötü okunuş"],
                 st["eskimiş çeviri"], st["boşluk okuması"], st["boşluk doldu"], st["model satır"],
                 st["model ms"] // max(1, st["model satır"]), st["model önbellek"], st["model düzeltme"],
                 st["susturulan"], hedged - before, self.grabber.last_backend or "?")
        log.info("Okuyucu son %d sn: %d okuma yazı durulunca, %d okuma süre dolunca (olduğu gibi), %d ikinci (beyaz "
                 "yazı) okuma (%.1f Mpx), %d yeniden okuma olağan okumaya devredildi; duran yazı: bakış başına "
                 "ortalama %.1f şerit tutuldu (yeniden okunmadı), %d bozuk ilk okunuş düzeltildi, %d sayı güncellendi",
                 int(span), st["durulmuş okuma"], st["zorla okuma"], st["ikinci okuma"],
                 st["ikinci okuma kpx"] / 1000.0, st["yeniden okuma devri"],
                 st["tutulan şerit"] / max(1, st["bakış"]), st["düzeltilen okunuş"], st["değişen sayı"])
        if st["hızlı çeviri"] or st["düzeltme isteği"]:
            log.info("Hızlı kip son %d sn: %d yazı önce bilgisayardaki modelle çevrildi (ortalama %d ms), %d şeridi "
                     "okumadan ortalama %d ms sonra kondu; çevrim içi çeviri %d kez geldi (okumadan ortalama %d ms "
                     "sonra): %d şeridin çevirisi değişti, %d aynı kaldı, %d şerit kalktı, %d kez gelmedi",
                     int(span), st["hızlı çeviri"], st["hızlı çeviri ms"] // max(1, st["hızlı çeviri"]),
                     st["hızlı şerit"], st["hızlı şerit gecikmesi ms"] // max(1, st["hızlı şerit"]),
                     st["düzeltme gelen"], st["düzeltme gecikmesi ms"] // max(1, st["düzeltme gelen"]),
                     st["hızlı: düzeltilen"], st["hızlı: aynı kalan"], st["hızlı: kalkan şerit"],
                     st["hızlı: düzeltme gelmedi"])
        # Yukarıda adıyla yazılmayan sayaçlar da günlüğe girer: sonradan eklenen kuralların sayaçları
        # ("sözlük kararı", "bekletilen okunuş", "model uzatma" …) yalnızca raporun toplamına girerse
        # hangi yarım dakikada ne olduğu günlükten görülemez. Yalnızca sayaç adı ve sayı yazılır.
        rest = sorted((k, v) for k, v in st.items() if v and k not in st.read)
        if rest:
            log.info("Öteki sayaçlar son %d sn: %s", int(span), ", ".join(f"{k} {v}" for k, v in rest))
        self._log_wgc(int(span))

    def _log_wgc(self, span: int) -> None:
        """WGC yardımcı sürecinin son yarım dakikadaki sayıları. Önceden yalnızca süreç kapanırken
        yazılıyordu; program kapanırken o satır yazılamadan çıkıldığı için kayıtlarda hiç yoktu."""
        try:
            got = self.grabber.wgc_totals()
        except Exception:  # noqa: BLE001 — tanı satırı; okumayı etkilememeli
            return
        if not (isinstance(got, tuple) and len(got) == 2 and isinstance(got[1], dict)):
            return
        gen, total = got
        old_gen, old = getattr(self, "_wgc_logged", (0, {}))
        base = old if old_gen == gen else {}      # (süreç yeniden açıldıysa sayıları baştan başlamıştır)
        self._wgc_logged = (gen, dict(total))
        try:
            d = {k: float(total.get(k) or 0) - float(base.get(k) or 0)
                 for k in ("bakis", "kare", "eski", "kopya", "ms", "surec_ms")}
        except (TypeError, ValueError):
            return
        if d["bakis"] <= 0:
            return
        detail = ""
        try:
            # yardımcı sürecin bakışta nereye zaman harcadığı: bakış uzarsa nedeni buradan görülsün
            def diff(key: str) -> float:
                return float(total.get(key) or 0) - float(base.get(key) or 0)

            measured = diff("olcum")
            parts = {name: diff("p_" + name) / measured for name in yakala_wgc.PARTS} if measured > 0 else None
            cores, was = total.get("cekirdek") or {}, base.get("cekirdek") or {}
            cores = {k: int(v) - int(was.get(k, 0)) for k, v in cores.items() if int(v) - int(was.get(k, 0)) > 0}
            detail = yakala_wgc.breakdown_text(parts, diff("cpu_ms") / d["bakis"], diff("hata") / d["bakis"], cores)
            detail = " (yardımcı süreçte: %s)" % detail if detail else ""
        except Exception:  # noqa: BLE001 — tanı ayrıntısı; satırın kendisi yazılsın
            detail = ""
        log.info("Ekran yakalama (WGC) son %d sn: %d bakış (bakış başına %.1f ms, bunun %.1f ms'si yardımcı süreçte), "
                 "%d kare geldi, %d karede ekran değişmemişti, kare başına %.1f kopya%s", span, int(d["bakis"]),
                 d["ms"] / d["bakis"], d["surec_ms"] / d["bakis"], int(d["kare"]), int(d["eski"]),
                 d["kopya"] / max(1.0, d["kare"]), detail)

    def perf_snapshot(self) -> dict:
        """Performans raporu için birikimli sayaçlar (başka iş parçacığından çağrılır)."""
        for _ in range(3):
            try:
                total = collections.Counter(self._totals)
                total.update(dict(self._stats))
                return dict(total)
            except RuntimeError:              # o anda sayaç değişti: bir daha
                continue
        return dict(self._totals)

    FIX_AFTER_S = 0.25      # ilk okunuştan en az bu kadar sonra alınan okunuş onu düzeltebilir
    FIX_MAX = 2             # bir yazının okunuşu en çok bu kadar kez düzeltilir (şerit okunuştan okunuşa gezmesin)

    def _verdict(self, new: str, old: str) -> int:
        """Aynı yazının iki okunuşu: yenisi sözlüğe göre daha mı düzgün (+1), daha mı bozuk (-1), bilinmiyor mu (0)?
        Yalnızca ekran İngilizce okunurken (sözcük listesi İngilizce); screen.word_check ayarıyla kapatılır."""
        if not self.cfg.get("screen.word_check", True) or not str(self.ocr.lang_tag or "").lower().startswith("en"):
            return 0
        return sozcukler.verdict(new, old)

    def _needless_fix(self, nb: Block, ob: dict) -> bool:
        """Sonraki okunuş, gösterilen çevirinin okunuşunu yalnızca şurada mı düzeltiyor: sözcüğün ucundaki
        işaret (köşeli ayraç, ünlem) ilk okumada benzediği harf olarak okunmuş, sözcüğün kendisi doğru ("[chuckle]"
        yerine "[chuckleJ")? Çevirmen böyle yazıyı doğru anlar; yazı düzeltilip yeniden çevrilince çevirinin yalnızca
        sözcükleri değişir, okuyan baştan okumak zorunda kalır. Örnek: "[chuckleJ Not a human one,
        that's for sure." → "[kıkırdama] Bir insan olmadığı kesin."; 1,2 sn sonra "[chuckle] …" okununca şerit
        "[kıkırdama] Bir insan değil, orası kesin." oldu.

        Yalnızca şu koşulların hepsi varsa: ekran İngilizce okunuyor ve sözcük listesi açık; işaretli sözcük bilinen
        bir sözcük, harfli hâli değil; gösterilen çeviride harfli (bozuk) sözcük olduğu gibi durmuyor (duruyorsa
        çevirmen onu anlamamıştır: düzeltme uygulanır).

        Öyleyse True döner ve şeridin yazısı düzgün okunuşla değiştirilir (çevirisi ve yeri aynı kalır): sonraki
        okumalar onunla karşılaştırılır, aynı okunuş bir daha gelince yazı "doğrulanmış" olur."""
        if not self.cfg.get("screen.word_check", True) or not str(self.ocr.lang_tag or "").lower().startswith("en") \
                or not sozcukler.available():
            return False
        shown = str(ob.get("translation") or "")
        pairs = _mark_read_as_letter(nb.text, str(ob.get("text") or ""))
        if not pairs or not shown:
            return False
        for bad, good in pairs:
            bad_words, good_words = sozcukler.tokens(bad), sozcukler.tokens(good)
            if not good_words or len(bad_words) != len(good_words):
                return False
            for bw, gw in zip(bad_words, good_words):
                if bw == gw:
                    continue
                if len(gw) < 3 or not sozcukler.known(gw) or sozcukler.known(bw):
                    return False
                if re.search(r"(?<!\w)" + re.escape(bw) + r"(?!\w)", shown, re.IGNORECASE):
                    return False                   # çeviride bozuk sözcük duruyor: çevirmen anlamamış
        ob["text"] = nb.text
        ob.pop("cand", None)
        self._stats["gereksiz düzeltme"] += 1
        return True

    def _mark_superseded(self, waiting: dict, started: float) -> None:
        """Çevirisi beklenen okunuşun yerine daha düzgünü çeviriye gidiyor: beklenenin çevirisi gelince gösterilmez."""
        self._live_superseded = {k_: t_ for k_, t_ in self._live_superseded.items() if started - t_ < 60.0}
        self._live_superseded[waiting["key"]] = started
        self._live_waiting = [wb for wb in self._live_waiting if wb is not waiting]
        self._stats["bekleyenin yerine geçen okunuş"] += 1

    def _pending_is_better(self, nb: Block, started: float) -> bool:
        """nb'nin yerinde çevirisi beklenen başka bir okunuş varsa ikisini sözlükle karşılaştırır. nb belirgin daha
        düzgünse bekleyen "yerine geçildi" diye işaretlenir (bkz. _supersedes); nb daha bozuksa True döner."""
        box = (nb.x, nb.y, nb.w, nb.h)
        for wb in list(self._live_waiting):
            src = wb.get("src")
            if not src or _rect_overlap(wb["rect"], box) < 0.7:
                continue
            if self._supersedes(nb, wb):
                self._mark_superseded(wb, started)
            elif self._same_reading(nb.text, src) and self._verdict(nb.text, src) < 0:
                return True
        return False

    def _same_reading(self, a: str, b: str) -> bool:
        """İki yazı aynı yazının iki okunuşu olacak kadar benziyor mu? (Aynı yerde art arda açılan iki eşya
        kutusunun açıklamaları değil: onlar başka yazılardır, sözlükle karşılaştırılmaz.)"""
        return self._overlap_ratio(normalize_for_compare(a), normalize_for_compare(b)) >= 0.7

    OWN_STRIP_LIMIT = 4      # WGC'de bu kadar kez (OWN_STRIP_WINDOW_S içinde) kendi şeridi okunursa DXGI'ya dönülür
    OWN_STRIP_WINDOW_S = 20.0

    def _own_strip_seen(self, now: float) -> None:
        """Okunan görüntüde programın kendi çeviri şeridi çıktı. Şeritler ekran görüntülerinden gizlenir (Windows'un
        "yakalamaya girmesin" ayarı; WGC'de de geçerli olması gerekir). WGC ile sık oluyorsa gizleme orada
        çalışmıyor demektir: program kendi çevirisini okuyup durmasın diye eski yönteme dönülür."""
        if not self.grabber.wgc_active():
            return
        self._own_seen.append(now)
        recent = [t for t in self._own_seen if now - t <= self.OWN_STRIP_WINDOW_S]
        if len(recent) >= self.OWN_STRIP_LIMIT:
            self._own_seen.clear()
            self.grabber.distrust("çeviri şeritleri yakalanan görüntüye giriyor")

    def _supersedes(self, nb: Block, waiting: dict) -> bool:
        """Çevirisi BEKLENEN yazının yerinde, sözlüğe göre belirgin daha düzgün bir okunuşu mu geldi?

        Yazı belirirken alınan ilk okunuş bozuk çıkabiliyor; çevirisi yoldayken (0,3-1 sn) yapılan sonraki okuma
        doğrusunu verse de "beklenen yazının başka okunuşu" diye atılıyor, bozuk okunuşun çevirisi gösteriliyordu.
        Yalnızca sözlük açıkça "daha düzgün" diyorsa (bkz. sozcukler.verdict) ve okunuş belirgin kısa değilse
        (satırın yarısı okunmuş olabilir): öteki bütün durumlarda eskisi gibi beklenen çeviri gösterilir."""
        src = waiting.get("src")
        if not src or looks_garbled(nb.text) or not plausible_text(nb.text):
            return False
        if text_score(nb.text) < text_score(src) - 2.5 or not self._same_reading(nb.text, src):
            return False
        return self._verdict(nb.text, src) > 0

    def _merge_reading_into(self, nb: Block, ob: dict) -> bool:
        """Gösterilen yazının yeni okunuşundaki bilinmeyen sözcükler, gösterilen okunuşta düzgünse oradan
        alınır (nb.text değişir; değiştiyse True). İki okunuşun ikisi de bir sözcüğü bozmuşsa ("…Jike… looking for."
        sonra "…like… wooking for.") birleşimleri doğru yazıdır ve gösterilenden düzgündür: _later_reading_wins onu
        geçirir. Yalnızca yeni okunuş bozuksa birleşim gösterilenin aynısı olur: şerit olduğu gibi kalır."""
        merge = self._word_merge()
        old = str(ob.get("text") or "")
        if merge is None or not old or nb.text == old:
            return False
        text = merge(nb.text, old)
        if text == nb.text:
            return False
        nb.text = text
        self._stats["birleşen okunuş"] += 1
        return True

    def _later_reading_wins(self, nb: Block, ob: dict, started: float) -> bool:
        """Ekrandaki şeridin yazısı, yazı daha belirirken (durulmadan, süre dolduğu için ya da kıpırdayan sahnenin
        üstünde) okunmuştu ve şimdi aynı yer başka okundu: sonraki okunuş geçerli mi?

        Örnek (Mudtooth'un konuşmaları): altyazı belirirken alınan ilk okunuş bozuktu ("Tm a
        ways Is here to answer'm if ya got'm.", "warh you... arn you.. Once you try a bite…"); yarım saniye sonraki
        okuma doğrusunu verdi ("I'll warn you... Once you try a bite, you'll want more.") ama "aynı yazının başka
        okunuşu, daha uzun değil" diye yok sayıldı: yanlış çeviri altyazı boyunca ekranda kaldı. Bozuk ilk okunuş
        çoğu kez daha ÇOK parçalıdır; "daha düzgün mü" puanı onu ayırt edemez. İlk okunuş bir kez daha aynı okunana
        dek kesin değildir; sonraki okunuş bozuk görünmüyor ve belirgin kısalmamışsa onun yerine geçebilir. Ölçüt
        yalnızca zaman değildir (eskiden sonraki okunuş geçerdi): sözlük karar verir, o da ayırt edemezse
        aynı okunuşun iki kez gelmesi beklenir (aşağıda). Durulmuş okunan ya da bir kez doğrulanmış yazı için eski
        kural sürer (kötü okunuş iyi şeridi bozmaz)."""
        if ob.get("sure") or "born" not in ob or started - float(ob["born"]) < self.FIX_AFTER_S:
            return False
        if int(ob.get("fixes", 0)) >= self.FIX_MAX:
            return False
        if normalize_for_compare(nb.text) == normalize_for_compare(ob["text"]) \
                or _letters_only(nb.text) == _letters_only(ob["text"]):
            return False                          # (yalnızca noktalama/kesme farkı: "Ill warn" / "I'll warn")
        if looks_garbled(nb.text) or not plausible_text(nb.text):
            return False
        if _letters_only(nb.text) in _letters_only(ob["text"]):
            # Öncekinin bir PARÇASI (önünden ışık geçti, satırın yarısı okundu: "Where can I find Ellen?" → "Where
            # can I"). Kısa yazıda iki sözcük eksiği aşağıdaki puan payının içinde kalıyor, yarım okunuş tam
            # çevirinin yerine geçiyordu (okumalar arasında 0,25 sn geçince).
            return False
        if text_score(nb.text) < text_score(ob["text"]) - 2.5:
            return False
        # iki okunuştan hangisinin doğru olduğuna ZAMAN değil SÖZLÜK karar verir (bkz. sozcukler.verdict).
        # Örnek (Cass'in dükkânı, altyazının arkasında parlayan bıçak): doğru okunan "Hey! You're back…"
        # 0,6 sn sonra "Hey! Youl ack…" okundu; "sonraki geçerlidir" kuralı doğru çeviriyi ("Geri döndün") yanlışıyla
        # ("Kabul et") değiştirdi, sonraki okumalar yine başka çıktı ("Neden? Neden?", "Neden? Şimdi. Neden?"): şerit
        # okunuştan okunuşa değişti. Sözlüğe göre daha bozuk okunuş geçmez, daha düzgünü hemen geçer.
        if sozcukler.changed_words(nb.text, ob["text"]):
            return True                           # başka bir sözcük geldi ("FIRE" → "SHOCK"): okunuş farkı değil
        if self._needless_fix(nb, ob):
            return False                          # çeviriyi değiştirmeyecek düzeltme: çeviri olduğu gibi kalır
        verdict = self._verdict(nb.text, ob["text"])
        if verdict:
            self._stats["sözlük kararı"] += 1
            return verdict > 0
        # Sözlük ayırt edemiyorsa (fark bilinen sözcüklerde, ya da ekran İngilizce okunmuyor) gösterilen çeviri TEK
        # bir farklı okunuşla değişmez. Aynı (başka) okunuş art arda iki kez gelirse o geçerlidir: üç okunuştan
        # ikisi birbirini tutmuştur. Arada ilk okunuş bir daha gelirse aday silinir (bkz. _live_read).
        key = _letters_only(nb.text)
        if ob.get("cand") == key:
            return True
        ob["cand"] = key
        self._stats["bekletilen okunuş"] += 1
        return False

    def _later_reading_wins_all(self, nb: Block, obs: list[dict], started: float) -> bool:
        """Aynı kural, ilk okunuş birkaç PARÇAYA bölünmüşse: yazı belirirken paragraf iki-üç ayrı şerit okundu (biri
        bozuk), sonraki okuma tek parça ve düzgün çıktı; hepsinin yerine geçer mi?

        Parçaların puanı toplanınca bozuk okunuşun fazladan sözcükleri ("A now. Good tale's…") doğru okunuşu
        "daha iyi değil" gösteriyor (21'e 22), tek parça okunuş için de eski kural yalnızca TEK şeride bakıyordu:
        parçalar ve yanlış çeviri kalıyordu. Koşullar tek şerittekiyle aynı: parçaların hiçbiri doğrulanmamış,
        hepsi en az FIX_AFTER_S önce okunmuş, sonraki okunuş bozuk görünmüyor ve belirgin kısa değil."""
        if len(obs) < 2:
            return False
        for ob in obs:
            if ob.get("sure") or "born" not in ob or started - float(ob["born"]) < self.FIX_AFTER_S \
                    or int(ob.get("fixes", 0)) >= self.FIX_MAX:
                return False
        if looks_garbled(nb.text) or not plausible_text(nb.text):
            return False
        joined = "".join(_letters_only(ob["text"]) for ob in sorted(obs, key=lambda o: (o["rect"][1], o["rect"][0])))
        if _letters_only(nb.text) in joined:
            return False                          # parçaların aynısı ya da bir kısmı: yeni bir okunuş değil
        whole = " ".join(str(ob["text"]) for ob in sorted(obs, key=lambda o: (o["rect"][1], o["rect"][0])))
        if self._verdict(nb.text, whole) < 0:
            self._stats["sözlük kararı"] += 1
            return False                          # sözlüğe göre daha bozuk: bkz. _later_reading_wins
        return text_score(nb.text) >= sum(text_score(ob["text"]) for ob in obs) - 2.5

    def _number_changed(self, nb: Block, ob: dict, k: int) -> bool:
        """Yerinde duran yazının içindeki sayı ekranda değişti mi ("Wave 3 of 10" → "Wave 4 of 10")?

        Bir rakamı farklı okunan yazı "aynı yazının başka okunuşu" sayılır (OCR "10%"u bir "18%" okur) ve eski şerit
        kalır: doğru, ama sayı gerçekten değiştiğinde şerit eski sayıyla kalıyordu. Ayırt eden, ekrandaki
        piksellerdir: yazının izinde bir arada birkaç piksel değiştiyse (bkz. _sig_delta; izin çoğu değiştiyse yazı
        kaymış ya da başka yazı gelmiştir, o ayrı) ve yeni okunuşta sayılar başkaysa (eksilmeden: okunamayan kalın
        sayı "değişti" sayılmaz) sayı değişmiştir."""
        new_n, old_n = _numbers(nb.text), _numbers(ob["text"])
        if new_n == old_n or not new_n or sum(new_n.values()) < sum(old_n.values()):
            return False
        delta = self._sig_delta(ob)
        if delta is None:
            return False
        base, lost_px, new_px = delta
        most = max(12.0, 0.1 * base)
        if np.count_nonzero(lost_px) > most or np.count_nonzero(new_px) > most:
            return False                          # yazı kaymış ya da tümden değişmiş: bir sayının değişmesi değil
        if _cluster_max(lost_px | new_px) <= self.HOLD_CLUSTER:
            return False                          # ekrandaki pikseller değişmedi: okunuş farkıdır
        return text_score(nb.text) >= text_score(ob["text"]) - 1.0

    def _worse_reading(self, new: dict, current: list[dict]) -> bool:
        """Yeni şerit, altında kalacak eski şeritlerin yerine geçmeye değmez mi: eskiler ekranda hâlâ aynı yazının
        üstünde (izleri değişmedi), sayılar aynı, yazı büyümedi (yeni satır yok) ve yeni okunuş belirgin biçimde
        (en az bir düzgün sözcük) daha iyi değil."""
        olds = [b for b in current if _rect_overlap(b["rect"], new["rect"]) >= 0.4]
        if len(olds) == 1:
            # Sözlük: aynı yazının daha bozuk okunuşu, yazının izi kıpırdayan zeminde bozulmuş olsa da
            # doğru şeridin yerine geçmez ("You're back" → "Youl ack"); daha düzgün okunuşu ise "en az bir sözcük
            # daha iyi" koşulu aranmadan geçer. Yazı büyüdüyse (eksik satır geldi) ya da sayısı değiştiyse karışmaz.
            verdict = self._verdict(new["text"], olds[0]["text"]) \
                if self._same_reading(new["text"], olds[0]["text"]) else 0
            if verdict > 0:
                return False
            if verdict < 0 and _numbers(new["text"]) == _numbers(olds[0]["text"]) \
                    and _area(new["rect"]) <= 1.25 * _area(olds[0]["rect"]):
                self._stats["sözlük kararı"] += 1
                return True
        if not olds or any(b.get("sig") is None or self._sig_gone(b) for b in olds):
            return False                          # izi olmayanın yazısının değişip değişmediği bilinemez
        old_numbers = collections.Counter()
        for b in olds:
            old_numbers += _numbers(b["text"])
        if _numbers(new["text"]) != old_numbers:
            return False                          # sayı değişti ya da geldi: yeni okunuş geçerli
        if _area(new["rect"]) > 1.25 * sum(_area(b["rect"]) for b in olds):
            return False                          # yazı büyüdü (ikinci satır, eksik sözcükler)
        if _new_words(new["text"], [b["text"] for b in olds]):
            return False                          # başka yazı ("FIRE" yerine "SHOCK"): iz ayırt edemedi, yenisi geçerli
        return text_score(new["text"]) < max(text_score(b["text"]) for b in olds) + 1.0

    @staticmethod
    def _overlap_ratio(a: str, b: str) -> float:
        return text_overlap(a, b)

    @staticmethod
    def _grown(new: str, old: str) -> bool:
        """Yeni okunuş eskisinin başına ya da sonuna en az bir düzgün sözcük eklenmiş hâli mi (eksik satırı da
        okundu, yazı uzadı)? Ortasına giren kırıntı (yandaki yazıdan "Mater!,") sayılmaz."""
        n, o = normalize_for_compare(new), normalize_for_compare(old)
        if n == o or len(n) <= len(o) or text_score(new) < text_score(old) + 1.0:
            return False
        added, noise = [], 0
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, o, n, autojunk=False).get_opcodes():
            if tag == "equal":
                continue
            if (i1 == 0 and j1 == 0) or (i2 == len(o) and j2 == len(n)):
                added.append(n[j1:j2])            # başa ya da sona eklenen
                noise += i2 - i1
            else:
                noise += max(i2 - i1, j2 - j1)    # ortada: yalnızca okuma farkı olabilir ("qulet", boşluk)
        return noise <= max(4, len(o) // 25) and text_score(" ".join(added)) >= 1.0

    HEAD_MIN_WORDS = 4      # baştaki kısa sözcük kuralı en az bu kadar sözcüklü yazıda işler ("back" → "Go back" değil)
    HEAD_LETTERS = 3        # ... eklenen sözcük en çok bu kadar harfliyse
    # Cümlenin başında anlamı değiştirmeyen sözcükler: bunlar sonradan okununca çeviri yeniden kurulmaz
    HEAD_FILLERS = frozenset(("so", "and", "but", "oh", "ah", "aw", "uh", "um", "er", "eh", "hm", "hmm", "huh", "ha",
                              "ok", "now", "yes", "hey"))

    @classmethod
    def _head_growth(cls, new: str, old: str) -> str | None:
        """Yeni okunuş, gösterilen yazının yalnızca BAŞINA tek bir kısa sözcük eklenmiş hâli mi? Öyleyse o
        sözcük (harfleri, küçük harfle); değilse None.

        Örnek: "So, I was on a scrounge with the Crazy 8—that
        was my gang back in the day." altyazısının ilk sözcüğü parlayan bir nesnenin üstündeydi. İlk okuma onu hiç
        görmedi ("I was on a scrounge…": çevirisi doğru ve eksiksizdi), sonrakiler "So," / "Sol." / "So" diye okudu.
        Her biri "yazı uzadı" sayıldı: şerit 4 saniyede üç kez yeniden kuruldu, bir kez de "Sol." okunuşunun yanlış
        çevirisiyle ("…Crazy 8'le kavgalıydım"). Yazı gerçekten uzadığında (eksik satır geldi, cümle eklendi) sona
        ya da başa birkaç sözcük eklenir; o durum bu kuralın dışındadır."""
        n, o = normalize_for_compare(new), normalize_for_compare(old)
        if len(o.split()) < cls.HEAD_MIN_WORDS:
            return None
        head = ""
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, o, n, autojunk=False).get_opcodes():
            if tag == "equal":
                continue
            if i1 == 0 and j1 == 0:
                if i2 > 0:
                    return None                   # baştaki sözcük DEĞİŞMİŞ ("l was" → "So, I was"): ekleme değil
                head = n[j1:j2]
            elif i2 == len(o) and j2 == len(n) and text_score(n[j1:j2]) >= 1.0:
                return None                       # sona da sözcük eklenmiş: yazı gerçekten uzamış
        letters = "".join(_LETTER.findall(head))
        if not letters or len(head.split()) != 1 or len(letters) > cls.HEAD_LETTERS:
            return None
        return letters

    def _head_counts(self, head: str, nb: Block, ob: dict, known) -> bool:
        """Başa eklenen kısa sözcük (bkz. _head_growth) yüzünden çeviri yeniden kurulsun mu?

        Anlamı değiştirmeyen sözcük ("So,", "And", "Oh") ya da bilinen bir sözcük olmayan kırıntı için hayır. Bilinen
        başka bir sözcük ("I", "No", "We": çeviriyi değiştirir) ancak aynı okunuş art arda iki kez gelirse sayılır:
        tek seferlik yanlış okunuş ("Sol.") şeridi değiştirmez."""
        self._stats["baştaki kısa sözcük"] += 1
        if head in self.HEAD_FILLERS or known is None or not known(head):
            ob.pop("head", None)
            return False
        key = _letters_only(nb.text)
        if ob.get("head") == key:
            self._stats["baştaki kısa sözcük"] -= 1
            return True
        ob["head"] = key
        return False

    JITTER = 0.3            # aynı yazının kutusu satır boyunun bu kadarından az KAYDIYSA şerit yerinde kalır
    JITTER_SIDE = 0.8       # ... tek bir yan kenarı (sol ya da sağ) bu kadarından,
    JITTER_EDGE = 0.5       # ... üst ya da alt kenarı bu kadarından az oynadıysa da (bkz. _box_jitter)
    # Büyüyen altyazı: az önce gösterilen altyazının altına yeni bir cümle eklenince (oyun iki konuşmayı alt
    # alta gösterir) yeni okunuş, eskisinin DEVAMIDIR. Gösterilen çeviri korunur, yalnız eklenen cümle çevrilir;
    # yeniden okunurken baştan düşen harf ("I will. I will." → "will. I will.") gösterilen yazıdan tamamlanır.
    GROW_WINDOW_S = 8.0      # gösterilen yazı bu kadar süre "az önce gösterildi" sayılır
    GROW_MIN_LETTERS = 12    # bundan kısa yazının devamı aranmaz (rastlantıyla tutmasın)
    GROW_HEAD = 3            # yeni okunuşun başından en çok bu kadar harf/boşluk düşmüş olabilir
    GROW_KEEP = 12           # akılda tutulan son gösterilen yazı sayısı
    PIECE_HOLDS = 2         # gösterilen yazının tek başına okunan parçası art arda bu kadar kez yok sayılır
    SCRAP_WHY = ("durgun", "kıpırtı")   # yazı belirmeden yapılan okumalar: kısa kırıntı buralarda çevrilmez

    @classmethod
    def _doubtful(cls, text: str, known) -> bool:
        """Bu yeni yazı, bozuk parçayla okunmuş bir cümle mi (en az DOUBT_WORDS sözcük, içinde kırıntı parça:
        bilinmeyen küçük harfli sözcük, işaretli parça; bkz. _scrap_counts)? Ad ve başlıklar ("Mudtooth's Stew"),
        sayılar ve kısa etiketler böyle değildir. Sözcük listesi yoksa (known None) hiçbir yazı kuşkulu sayılmaz."""
        if known is None or len((text or "").split()) < cls.DOUBT_WORDS:
            return False
        return junk_words(text, known) > 0

    @classmethod
    def _box_jitter(cls, new_rect, old_rect, line_h: float) -> bool:
        """Aynı yazının yeni okunan kutusu, şeridin kutusundan yalnızca OCR'ın oynaması kadar mı farklı?

        Yazı gerçekten kaydıysa (imleçle kayan açıklama kutusu) karşılıklı iki kenar birlikte, aynı yöne kayar: o
        kayma satır boyunun JITTER katını geçince şerit de kayar. OCR'ın oynamasında ise tek kenar
        oynar, karşısındaki yerinde kalır (satırın başındaki harf ışığın altında kalıp okunmadı, alt satırın kuyruklu
        harfi kutuya girdi): bunda pay daha geniştir (yan kenar JITTER_SIDE, üst/alt kenar JITTER_EDGE)."""
        nx, ny, nw, nh = (float(v) for v in new_rect)
        ox, oy, ow, oh = (float(v) for v in old_rect)
        for a, b, loose in ((nx - ox, (nx + nw) - (ox + ow), cls.JITTER_SIDE),
                            (ny - oy, (ny + nh) - (oy + oh), cls.JITTER_EDGE)):
            together = min(abs(a), abs(b)) if a * b > 0 else 0.0      # iki kenarın birlikte kaydığı kadar
            if together > cls.JITTER * line_h or max(abs(a), abs(b)) > loose * line_h:
                return False
        return True

    GONE_WINDOW_S = 30.0     # kalkan şerit bu kadar süre akılda tutulur (bkz. _covered_rest)
    GONE_KEEP = 16           # ... en çok bu kadar şerit
    COVER_MIN_LETTERS = 12   # bundan kısa yazı "kapanan yazının başı" sayılmaz (kısa etiketler rastlantıyla tutmasın)
    COVER_TAIL = 2           # yarım okunuşun son bu kadar harfi yanlış olabilir (kutunun kestiği harf)
    HOLE_GAP = 3.0           # aynı satırdaki iki parçanın arası en çok bu kadar satır boyuysa aradaki "delik"tir
    HOLE_WINDOW_S = 3.0      # delikli okunuş bu süre içinde bir daha aynı okunursa olduğu gibi çevrilir

    def _note_gone(self, blocks) -> None:
        """Ekrana gönderilen şeritler öncekiyle karşılaştırılır; kalkanlar kısa süre akılda tutulur."""
        try:
            now = time.monotonic()
            cur = {(str(b.get("text", "")), tuple(int(v) for v in b.get("rect", ()))) for b in blocks}
            gone = [g for g in self._live_gone if now - g[2] <= self.GONE_WINDOW_S]
            gone.extend((text, rect, now) for text, rect in self._live_emitted - cur if len(rect) == 4)
            self._live_emitted = cur
            self._live_gone = gone[-self.GONE_KEEP:]
        except Exception:
            log.debug("Kalkan şeritler not edilemedi", exc_info=True)

    def _covered_rest(self, nb: Block, others: list[dict], now: float) -> bool:
        """Yeni okunuş, aynı yerde az önce duran (ya da şimdi yerinden edilen) yazının yalnızca BAŞI mı?

        Örnek (satıcı ekranı): eşya kutusu, üstteki sözün ("Whether it's cures, supplies, or just a listening
        ear—whatever it is, I'm happy to help.") sağını kapattı. Görünen yarım satır ("Whether it's cures, supplies,
        or jus") yeni bir yazı diye çevrildi ("İster tedavi olsun, ister malzeme."); şeridi bir kez 1,0, bir kez
        2,0 saniye durdu, bir kez de sağlam şeridin yerine geçti. Aynı köşeden başlayan, daha dar, cümleyi
        bitirmeyen ve harfleri eski yazının başıyla aynı (son COVER_TAIL harf dışında) okunuş böyledir. Cümleyi
        bitiren baş ("I'll take your scrap, sure.") tek başına da doğru çevrilir: o çevrilir."""
        text = (nb.text or "").strip()
        piece = _letters_only(text)
        if len(piece) < self.COVER_MIN_LETTERS or text.rstrip("\"'”’)")[-1:] in ".!?…":
            return False
        lh = max(8.0, float(nb.line_h or 0.0))
        head = piece[:len(piece) - self.COVER_TAIL]
        olds = [(str(ob.get("text") or ""), ob.get("rect")) for ob in others]
        olds += [(old, rect) for old, rect, t in self._live_gone if now - t <= self.GONE_WINDOW_S]
        for old, rect in olds:
            if not rect or len(rect) != 4:
                continue
            ox, oy, ow, oh = (float(v) for v in rect)
            if abs(nb.x - ox) > 0.6 * lh or abs(nb.y - oy) > 0.6 * lh:
                continue                              # aynı köşeden başlamıyor
            if nb.w > ow + 0.6 * lh or nb.y + nb.h > oy + oh + 0.6 * lh or nb.w * nb.h > 0.9 * ow * oh:
                continue                              # eskisinden küçük değil
            whole = _letters_only(old)
            if len(whole) >= len(piece) + 3 and whole.startswith(head):
                return True
        return False

    def _row_holes(self, found: list[Block]) -> set[int]:
        """Aynı satırda, aralarında küçük bir boşlukla duran iki yeni öbeğin kimlikleri; soldaki cümleyi
        bitirmiyor, sağdaki küçük harfle başlıyorsa: satırın ortası okunamamıştır.

        Örnek: yeni beliren "Welcome back, Traveler." altyazısı ilk okumada "Welcome bac" ve
        "raveler." diye iki parça geldi (arada 78 piksel: "k, T" okunamadı). İlk parça çevrilip 0,7 saniye "Hoş
        geldiniz bac" diye durdu; 0,8 saniye sonraki okuma satırın tamamını verdi. Yan yana duran ayrı yazılar
        ("SPC Buy" ile "RMB Inspect", "Buy" ile "Sell") birbirinden uzaktadır ve büyük harfle başlar. (Sözcük
        listesine bakılmaz: "bac" da "raveler" de listede var.)"""
        out: set[int] = set()
        if len(found) < 2:
            return out
        rows = sorted(found, key=lambda b: b.x)
        for i, a in enumerate(rows):
            left = (a.text or "").rstrip()
            if len(_LETTER.findall(left)) < 2 or left.rstrip("\"'”’)")[-1:] in ".!?…:;":
                continue                              # soldaki yazı orada bitiyor (ya da yalnızca sayı)
            for b in rows[i + 1:]:
                first = next((ch for ch in (b.text or "") if ch.isalpha()), "")
                if not first.islower():
                    continue                          # büyük harfle başlayan parça ayrı bir yazıdır (düğme, ad, başlık)
                lh = max(8.0, float(a.line_h or 0.0), float(b.line_h or 0.0))
                if max(a.h, b.h) > 1.6 * lh or max(a.h, b.h) > 1.6 * max(1.0, min(a.h, b.h)):
                    continue                          # tek satırlık, yakın boyda iki öbek değil (kayıtta 46 ve 33)
                if min(a.y + a.h, b.y + b.h) - max(a.y, b.y) < 0.6 * min(a.h, b.h):
                    continue                          # aynı satırda değiller
                if 0 < b.x - (a.x + a.w) <= self.HOLE_GAP * lh:
                    out.update((id(a), id(b)))
        return out

    def _hole_wait(self, nb: Block, now: float) -> bool:
        """Delikli okunan satır parçası ilk kez mi geldi (çevrilmesin, o yer hemen bir daha okunsun)? Aynı
        parça HOLE_WINDOW_S içinde bir daha gelirse ekrandaki yazı gerçekten öyledir: beklenmez."""
        key = _letters_only(nb.text)
        holes = {k: t for k, t in self._live_holes.items() if now - t <= self.HOLE_WINDOW_S}
        seen = key in holes
        if not seen:
            holes[key] = now
        self._live_holes = holes
        return not seen

    def _note_shown(self, text: str, rect, now: float) -> None:
        """Şeridi konan yazı kısa süre akılda tutulur (bkz. _grown_from)."""
        shown = [s for s in self._live_shown if now - s[2] <= self.GROW_WINDOW_S and s[0] != text]
        shown.append((str(text), tuple(rect), now))
        self._live_shown = shown[-self.GROW_KEEP:]       # (yeni liste: çeviri iş parçacıkları eskisini okuyor olabilir)

    @staticmethod
    def _grown_near(rect, old_rect) -> bool:
        """Yeni okunuşun kutusu, az önce gösterilen yazının yerinde ya da hemen üstünde/altında mı?"""
        x, y, w, h = rect
        ox, oy, ow, oh = old_rect
        across = min(x + w, ox + ow) - max(x, ox)
        if across < 0.5 * min(w, ow):
            return False
        gap = max(y, oy) - min(y + h, oy + oh)
        return gap <= 2 * max(1, min(h, oh))

    def _grown_from(self, text: str, now: float, rect=None) -> tuple[str, str, str] | None:
        """Bu yazı, az önce gösterilen bir altyazının DEVAMI eklenmiş hâli mi? Öyleyse (gösterilen yazı,
        eklenen bölüm, yazının tam hâli); değilse None.

        Oyun art arda gelen iki konuşmayı alt alta gösterebiliyor: önce "I will. I will. Just need some quiet time
        first is all.", yarım saniye sonra altına "How can ol' Reggie help you today?". İkisi tek öbek okunur.
        Örnek: yeniden okunurken baştaki "I" düştü ("will. I will. …"), yazının tamamı yeniden
        çevrildi ve çeviri 1,2 sn "irade. Yapacağım. …" diye başladı. Yeni okunuş, gösterilen yazının (baştan en
        çok GROW_HEAD harfi eksik) aynısıyla başlıyor ve ardından yeni cümle geliyorsa: baş, gösterilen yazıdan
        tamamlanır (bkz. _live_read); çevirisi gösterilen çeviri + yalnızca eklenen bölümün çevirisidir (bkz.
        _tr_one): gösterilen bölüm değişmez, istek de kısalır. Gösterilen yazı cümle sonuyla bitmiyorsa (harf harf
        beliren yazı) kural işlemez: yarım cümlenin devamı ayrı çevrilemez."""
        best = None
        for old, old_rect, shown in self._live_shown:
            if now - shown > self.GROW_WINDOW_S or len(_letters_only(old)) < self.GROW_MIN_LETTERS:
                continue
            if not _SENTENCE_DONE.search(old) or len(text) <= len(old) - self.GROW_HEAD:
                continue
            if rect is not None and not self._grown_near(rect, old_rect):
                continue
            for k in range(self.GROW_HEAD + 1):
                tail = old[k:].lstrip() if k else old
                if k and (len(tail) < len(old) - self.GROW_HEAD or not tail):
                    break
                if not text.startswith(tail):
                    continue
                rest = text[len(tail):]
                if not rest[:1].isspace():
                    continue
                rest = rest.strip()
                if len(rest.split()) < 2 and len(_letters_only(rest)) < 8:
                    continue
                if best is None or len(old) > len(best[0]):
                    best = (old, rest, old + " " + rest)
                break
        return best

    @staticmethod
    def _piece_of_shown(nb: Block, ob: dict) -> bool:
        """Yeni okunan öbek, ekrandaki şeridin (ob) yazısının bir PARÇASI mı: harfleri şeridin yazısında aynen
        geçiyor, kutusu şeridin içinde ve ondan belirgin küçük?

        Örnek: "His stew's pretty good too, once you get used to the smell.
        It'll keep you on your feet for days." altyazısının şeridi 1,6 saniyedir duruyordu; kılıcın ışığı ilk satırın
        başından geçerken yapılan okuma aynı yerden yalnızca "Hiss" okudu ("His s|tew's": ışığın solunda kalan
        parça). Başka bir yazı geldi sanılıp şerit kaldırıldı, yerinde 0,8 saniye "Hiss ." şeridi durdu, altyazı
        açıkta kaldı; sonra şerit yeniden kuruldu. "Hiss" bilinen bir sözcük olduğu için bozuk yankı (bkz.
        _garbled_echo) sayılmamıştı."""
        piece, whole = _letters_only(nb.text), _letters_only(str(ob.get("text") or ""))
        if len(piece) < 3 or 2 * len(piece) > len(whole) or piece not in whole:
            return False
        rect = (nb.x, nb.y, nb.w, nb.h)
        return 2 * _area(rect) <= _area(ob["rect"]) and _rect_overlap(ob["rect"], rect) >= 0.8

    @staticmethod
    def _garbled_echo(nb: Block, ob: dict, known) -> bool:
        """Yeni okunan öbek, ekrandaki şeridin (ob) yazısının içinden bozuk parçalarla okunmuş bir kırıntı mı?

        Örnek: "But the crystals he sells … might be just what you're looking for." altyazısının
        şeridi 1,7 saniyedir duruyordu; durgun yer okuması aynı yerden yalnızca "•sq.,J99king€ o looking for.."
        okudu. Başka bir yazı geldi sanılıp doğru şerit kaldırıldı, yerine 6 saniye "•sq.,J99king€ o arıyorum.."
        şeridi durdu. Kırıntı: içinde bozuk parça var, kutusu şeridin içinde ve ondan küçük, düzgün sözcüklerinin
        hepsi şeridin yazısında geçiyor (en az biri) ve yeni bir sözcük getirmiyor. Düzgün okunmuş kısa yeni
        altyazı ("The Ward?") kırıntı değildir: bozuk parçası yoktur."""
        if _scrap_counts(nb.text, known)[0] <= 0:
            return False
        rect = (nb.x, nb.y, nb.w, nb.h)
        if _area(rect) >= _area(ob["rect"]) or _rect_overlap(ob["rect"], rect) < 0.5:
            return False
        return bool(_clean_words(nb.text) & _clean_words(ob["text"])) and not _new_words(nb.text, [ob["text"]])

    VARIANT_OVERLAP = 0.5   # bozuk okunuşun en az bu kadarı gösterilen yazıda aynı sırayla geçer (bkz. text_overlap)

    @classmethod
    def _garbled_variant(cls, nb: Block, ob: dict, known) -> bool:
        """Yeni okunan öbek, ekrandaki şeridin (ob) yazısının BOZUK (çoğu kez de eksik) bir okunuşu mu:
        yarısı onunla ortak, onda olmayan sözcüklerinin hepsi onun bir sözcüğünün bozuk hâli ve içlerinde sözcük
        listesinde olmayan var mı? (known: sozcukler.known; liste yoksa kural işlemez.)

        Örnek: "Howdy! What ya need?" doğru okunup çevrildi ("Merhaba! Neye ihtiyacın var?"); yarım
        saniye sonraki yoklama aynı görüntüyü "Howdy! Whet-ya" okudu. Yazıların ortak bölümü 0,7'nin altında kaldığı
        (0,64) için "aynı yazının başka okunuşu" sayılmadı; "whet-ya" tek sözcük sayıldığı için "yeni sözcük" de
        getiriyordu: başka bir yazı geldi sanıldı, doğru şerit kalktı, bir saniye "Selam! Whet-ya" şeridi durdu,
        "need?" açıkta kaldı. Bozuk yankı kuralı (bkz. _garbled_echo) kırıntı aradığı için tutmadı: "Whet-ya"da
        işaret yok. Böyle okunuş aynı yazının başka okunuşu sayılır (bkz. _live_read): daha düzgün değilse şerit
        olduğu gibi kalır. Yazının izi gitmişse (ekrandaki yazı gerçekten değişti) kural işlemez; onu çağıran bakar.
        Okunuşun uzunluğuna bakılmaz: harfleri çift okunmuş hâli ("Howdy!! Wheet-ya nneed") gösterilenden uzundur ama
        o da aynı görüntünün bozuk okunuşudur (denemede doğru şeridi kaldırıyordu). Gerçekten uzayan yazı yeni sözcük
        getirir; o bu kurala girmez.

        Sözcüklerinin hepsi gösterilen yazıda geçen DÜZGÜN kısa yazı ("…what you're looking for." şeridinin yerinde
        "Looking for what?") bozuk okunuş değildir: yeni altyazı olabilir, eski kurallar karar verir."""
        old = str(ob.get("text") or "")
        if known is None:
            return False
        if text_overlap(normalize_for_compare(nb.text), normalize_for_compare(old)) < cls.VARIANT_OVERLAP:
            return False
        mine, theirs = _WORD_DASH.sub(" ", nb.text), _WORD_DASH.sub(" ", old)     # "Whet-ya" → "Whet ya"
        words, shown = _clean_words(mine), _clean_words(theirs)
        if not words & shown or not any(not known(w) for w in words - shown):
            return False
        if _rect_overlap(ob["rect"], (nb.x, nb.y, nb.w, nb.h)) < 0.5:
            return False
        return not _new_words(mine, [theirs])

    @staticmethod
    def _same_place(nb: Block, ob: dict) -> bool:
        """Yeni okunan öbek, ekrandaki şeridin yazısıyla aynı yerde mi (üst üste biniyor)?"""
        ox, oy, ow, oh = ob["rect"]
        ix = min(nb.x + nb.w, ox + ow) - max(nb.x, ox)
        iy = min(nb.y + nb.h, oy + oh) - max(nb.y, oy)
        if ix <= 0 or iy <= 0:
            return False
        return ix * iy >= 0.3 * min(nb.w * nb.h, ow * oh)

    @staticmethod
    def _same_block(norm: str, nb: Block, ob: dict) -> bool:
        """Yeni okunan öbek, ekrandaki şeridin yazısı mı (aynı yazı, aşağı yukarı aynı yer)?"""
        ox, oy, ow, oh = ob["rect"]
        lh = max(float(ob.get("line_h") or oh or 1), nb.line_h, 1.0)
        if abs((nb.y + nb.h / 2) - (oy + oh / 2)) > 2 * lh or abs((nb.x + nb.w / 2) - (ox + ow / 2)) > 6 * lh:
            return False
        old_lh = float(ob.get("line_h") or 0.0)
        if old_lh > 0 and nb.line_h > 0 and not 0.8 <= nb.line_h / old_lh <= 1.25 and len(norm.split()) <= 2:
            # Aynı kısa yazının (düğme, başlık) başka boydaki örneği başka bir yazıdır: örnek, "Buy"
            # sekme başlığının şeridi hemen yanında açılan eşya kutusunun (üçte iki boydaki) "Buy" düğmesine
            # taşınıyor, kutu kapanınca başlığın yarısını açıkta bırakan küçük, kaymış bir şerit olarak kalıyordu.
            return False
        old = normalize_for_compare(ob["text"])
        return norm == old or similarity(norm, old) >= 0.9

    @staticmethod
    def _same_line(a: str, b: str) -> bool:
        limit = 0.85 if max(len(a), len(b)) >= 20 else 0.95   # kısa satırlarda daha sıkı
        return similarity(a, b) >= limit

    def _init_ocr(self, tag: str) -> None:
        target = str(self.cfg.get("incoming_target") or "tr").split("-")[0].lower()
        if str(tag or "").split("-")[0].lower() == target:
            # Oyun yazısını çevrileceği dilde okumanın anlamı yok; Türkçe okuyucu İngilizceyi bozuk okuyor ("Eşc
            # Back", "FİRE", "Regınalö"). Ayar yanlışlıkla değiştiyse (fare tekerleği) İngilizce okunur.
            log.warning("Ekran okuma dili %s çeviri diliyle aynı: en-US kullanılıyor", tag)
            tag = "en-US"
        ok = self.ocr.init(tag)
        log.info("Ekran okuma dili: %s (istenen %s; yüklü: %s)%s", self.ocr.lang_tag, tag,
                 ", ".join(self.ocr.installed) or "-", f" — {self.ocr.warning}" if self.ocr.warning else "")
        if ok and self.cfg.get("screen.line_reader", True) and str(self.ocr.lang_tag or "").lower().startswith("en"):
            if self.reader.load():
                try:   # ilk çalıştırma yavaştır: şimdi yapılsın, ilk altyazıda değil
                    self.reader.read([np.zeros((40, 240, 3), np.uint8)])
                except Exception:
                    log.debug("Satır okuyucu ısıtılamadı", exc_info=True)
                if self.cfg.get("screen.line_finder", True) and self.finder.load():
                    try:
                        self.finder.find(np.zeros((64, 320, 3), np.uint8), 1.0)
                    except Exception:
                        log.debug("Satır bulucu ısıtılamadı", exc_info=True)
        if ok:
            msg = f"Hazır · dil: {self.ocr.lang_tag}"
            self.on_status(self.ocr.warning or msg, "warn" if self.ocr.warning else "ok")
        else:
            self.on_status(self.ocr.error or "OCR açılamadı", "error")
        if self.on_ready:
            self.on_ready(list(self.ocr.installed), self.ocr.lang_tag or "")
