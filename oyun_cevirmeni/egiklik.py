"""Windows okuyucusunun "eğik yazı" çıktısını asıl görüntünün koordinatlarına çevirir.

Windows.Media.Ocr, görüntüdeki yazıyı eğik bulursa görüntüyü kendi içinde döndürür ve sözcük kutularını O
DÖNDÜRÜLMÜŞ görüntünün koordinatlarında verir (belgesi: kutu, "TextAngle 0 iken" bulunduğu yere göredir); açıyı
OcrResult.TextAngle'da bildirir (yazının, görüntünün ortası çevresinde saat yönünde kaç derece döndüğü).

Bu açıya bakılmazsa okuma bozulur. Bir kayıtta
(Remnant 2, 2560x1440) okuyucu sahneyi eğik sanmıştı: aynı karenin düz okumasında "Ward 13" (asıl yeri 1268,58;
91x17) "Ward 73" diye 1338,172'de 89x34 boyunda, "Prism enhancements are available" (1050,438) parça parça
1040,498 ve 1185,529'da geldi; şeritler yazının 100-150 piksel aşağısına kondu ("çimentolar mevcuttur",
"73. Bölge"). Üç satırın kayması da görüntünün ortası çevresinde tek bir 12,1 derecelik dönmeyle açıklanıyor;
kutuların şişkinliği de eğik duran sözcüğü saran dik kutunun ölçüsü (en x sin + boy x cos).

Burada yapılan: sözcük kutularının ortası görüntünün ortası çevresinde geri döndürülür.
  - Oyun yazısı yataydır. Geri döndürülünce satırlar yatay çıkıyorsa okuyucu YANILMIŞTIR: kutular gerçek boya
    indirilir; okuma "yanlış alarm" diye işaretlenir (yazısı yanlış döndürülmüş görüntüden okunduğu için bozuk
    olabilir: çağıran bir de beyaz yazı okumasıyla doğrular).
  - Satırlar eğik çıkıyorsa yazı gerçekten eğiktir: kutu, eğik sözcüğü saran dik kutuya büyütülür.

Açının işareti: belgeye göre saat yönü artıdır. Yine de ona güvenilmez:
iki yön de denenir, satırları belirgin biçimde daha yatay yapan yön seçilir ve hatırlanır.
"""
from __future__ import annotations

import math
from statistics import median

MIN_DEG = 0.2       # bundan küçük açı yok sayılır (kayması yarım pikselin altında kalır)
WRONG_DEG = 2.0     # geri döndürülünce yatay çıkan ve açısı bundan büyük olan okuma: okuyucu yanıldı
SIGN_GAIN = 0.35    # öteki yön, satırların eğimini açının en az bu kadarı ölçüsünde azaltıyorsa o yön doğrudur


def normalize(angle) -> float:
    """Açıyı (-180, 180] aralığına indirir (okuyucu -12 yerine 348 de verebilir); sayı değilse 0."""
    try:
        a = float(angle)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(a):
        return 0.0
    a = (a + 180.0) % 360.0 - 180.0
    return 180.0 if a == -180.0 else a


def turn(x: float, y: float, cx: float, cy: float, deg: float) -> tuple[float, float]:
    """(x, y) noktasını (cx, cy) çevresinde, ekranda saat yönünde deg derece döndürür (y aşağı doğru artar)."""
    r = math.radians(deg)
    c, s = math.cos(r), math.sin(r)
    dx, dy = x - cx, y - cy
    return cx + dx * c - dy * s, cy + dx * s + dy * c


def _slant(lines, cx: float, cy: float, deg: float):
    """Sözcük ortaları deg kadar döndürülünce satırların yataydan sapması (derece); ölçülemiyorsa None.
    Yalnızca en az iki sözcüklü ve ilk ile son sözcüğünün ortaları arası yeterince açık (en az 30 piksel ve en kısa
    sözcük kutusunun bir buçuk katı) satırlar ölçülür; en uzun üç satırın ortancası alınır (kısa satırda bir-iki
    piksellik oynama birkaç derece eder)."""
    found = []
    for _text, words in lines:
        if len(words) < 2:
            continue
        pts = [turn(w[1] + w[3] / 2.0, w[2] + w[4] / 2.0, cx, cy, deg) for w in words]
        pts.sort()
        (x0, y0), (x1, y1) = pts[0], pts[-1]
        if x1 - x0 < max(30.0, 1.5 * min(float(w[4]) for w in words)):
            continue
        found.append((x1 - x0, abs(math.degrees(math.atan2(y1 - y0, x1 - x0)))))
    found.sort(reverse=True)
    return median(slope for _extent, slope in found[:3]) if found else None


def untilt(lines, angle, w: float, h: float, sign: int = 0):
    """lines: [(satırın yazısı, [(sözcük, x, y, en, boy), …])], kutular okuyucunun döndürdüğü görüntüde;
    angle: OcrResult.TextAngle; w, h: okunan görüntünün ölçüsü; sign: daha önce öğrenilen yön (0: bilinmiyor).

    Döner: (asıl görüntünün koordinatlarındaki satırlar, bilgi). Açı yok sayılacak kadar küçükse satırlar olduğu
    gibi, bilgi None döner. bilgi: {"aci": derece, "isaret": +1 | -1, "ogrenildi": yön bu okumadan mı çıktı,
    "yatay": geri döndürülünce satırlar yatay mı, "yanlis": okuyucu yanıldı mı (yatay ve açı >= WRONG_DEG),
    "egim": seçilen yönde satırların ölçülen eğimi | None}."""
    a = normalize(angle)
    if abs(a) < MIN_DEG or not lines:
        return lines, None
    cx, cy = float(w) / 2.0, float(h) / 2.0
    plus, minus = _slant(lines, cx, cy, a), _slant(lines, cx, cy, -a)
    best, learned = (sign if sign in (1, -1) else 1), False
    if plus is not None and minus is not None:
        gain = max(1.0, SIGN_GAIN * abs(a))     # (küçük açıda ölçüm oynaması yön seçtirmesin)
        if minus + gain < plus:
            best, learned = -1, True
        elif plus + gain < minus:
            best, learned = 1, True
    slope = plus if best > 0 else minus
    if slope is not None:
        flat = slope < max(0.6, SIGN_GAIN * abs(a))
    else:
        flat = abs(a) >= WRONG_DEG              # ölçülemiyor (tek sözcüklü satırlar): oyun yazısı yataydır
    r = math.radians(abs(a))
    c, s = abs(math.cos(r)), abs(math.sin(r))   # (baş aşağı yazıda, 180 derece, kutunun ölçüsü yine artı)
    k = c * c - s * s
    out = []
    for text, words in lines:
        moved = []
        for word in words:
            t, x, y, ww, hh = word[0], float(word[1]), float(word[2]), float(word[3]), float(word[4])
            mx, my = turn(x + ww / 2.0, y + hh / 2.0, cx, cy, best * a)
            if flat and k > 0.2:
                # kutu, eğik duran sözcüğü saran dik kutuydu: sözcüğün kendi eni ve boyu
                w0 = min(ww, max(0.8 * ww, (ww * c - hh * s) / k))
                h0 = min(hh, max(0.2 * hh, 3.0, (hh * c - ww * s) / k))
            elif flat:
                w0, h0 = ww, hh
            else:
                w0, h0 = ww * c + hh * s, ww * s + hh * c       # gerçekten eğik yazı: onu saran dik kutu
            moved.append((t, mx - w0 / 2.0, my - h0 / 2.0, w0, h0))
        moved.sort(key=lambda q: q[1])
        out.append((text, moved))
    info = {"aci": round(a, 2), "isaret": best, "ogrenildi": learned, "yatay": bool(flat),
            "yanlis": bool(flat and abs(a) >= WRONG_DEG), "egim": None if slope is None else round(slope, 2)}
    return out, info
