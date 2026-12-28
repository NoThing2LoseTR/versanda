"""Satır bulucu: görüntüdeki yazı satırlarının YERİNİ PP-OCRv4 yazı bulma modeliyle (onnxruntime, işlemcide) bulur.

Windows OCR, parlak ve karışık zemindeki altyazıyı parça parça okuyor, kimi satırı hiç okumuyor (örnek:
Remnant 2'de Cass'in sahnesi: "But the crystals he sells are like nothing I've ever seen—might be just what
you're / looking for." yazısından bir okumada yalnızca 'the crys', 'I he sells are like nothing live ever seen—might'
ve 'oo' geldi; ikinci satır yok). Satır okuyucu (satir_oku) harfleri doğru okuyor ama neresini okuyacağını Windows'un
kutularından öğreniyordu: parça kutuları yanındaki yazıya doğru uzatılıp ayrı ayrı okunuyor, üst üste binen okunuşlar
sonradan birleştirilmeye çalışılıyordu ("…nothing ever seen- othing Ive ever seen—might…", "some me place").

Bu model satırın yerini zeminden bağımsız bulur: kayıtların en zor altyazı karelerinde iki satırı da
buldu, satır okuyucu o kutulardan ikisini de doğru okudu. Böylece her satır TEK kutudan TEK kez okunur; Windows'un
hiç görmediği satır da ("feet for days.") bulunur.

Model: PaddleOCR PP-OCRv4 yazı bulma (ch_PP-OCRv4_det, Apache-2.0; RapidOCR'ın ONNX çevirisi). Çıktısı her piksel
için "yazının çekirdeği mi" olasılığıdır: satırın ortasından geçen, satırdan ince ve kısa bir şerit (kernel). Yazının
kutusu kabaca çekirdeğin her yana çekirdek boyunun yarısı kadar büyütülmüşüdür (bkz. text_box). Çekirdek satırın
YERİNİ güvenilir verir, BOYUNU vermez (aynı yazıda yazı boyunun 0,5-0,95 katı arasında oynuyor): şeridin konacağı
kutu ve satır okuyucuya verilecek kırpıntı yazı boyuna ve mürekkebe göre kurulur (screen_ocr.ScreenWorker._fit_found).
"""
from __future__ import annotations

import logging
import time
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

MODEL_FILE = "satir_bulucu.onnx"

THRESH = 0.3          # olasılığı bundan büyük piksel çekirdektir (PaddleOCR'ın varsayılanı)
MIN_SCORE = 0.6       # çekirdeğin ortalama olasılığı en az bu kadar olmalı
JOIN_GAP = 1.3        # aynı satırdaki iki çekirdek arası boşluk, çekirdek boyunun en çok bu katıysa tek satırdır
#                       (daha genişi ayrı kalır: açıklama satırının 1,1 yazı boyu solundaki fiyat "250" satıra
#                       katılıp "250 weight to it, while…" okunuyordu; aynı satırın ayrı kalan parçalarını zaten
#                       satır birleştirme toplar)
TEXT_GROW = 0.5       # yazı kutusu ≈ çekirdek + her yana bu × çekirdek boyu (ölçüm, 234 temiz satır: sol 0,54,
#                       sağ 0,43, üst 0,50, alt 0,62 [aşağı uzanan harf yoksa 0,30])
READ_GROW = 0.85      # çekirdeğin çevresinde "bu satıra ait" sayılan pay (PaddleOCR'ın "unclip" payı kadar)


def default_model_path() -> Path:
    return Path(__file__).resolve().parent / "veri" / MODEL_FILE


def kernels(prob: np.ndarray, thresh: float = THRESH, min_score: float = MIN_SCORE) -> list[tuple]:
    """Olasılık haritasındaki çekirdekler: [(x0, y0, x1, y1, puan)], harita pikselinde (x1, y1 dışta).

    Birbirine değen pikseller bir çekirdektir (satır satır "koşu"lar birleştirilerek bulunur: numpy ile, başka
    kütüphane gerekmez). Çok küçük, puanı düşük ya da kutusunu doldurmayan (eğri, dağınık: sahnedeki desen) parçalar
    atılır."""
    if prob is None or prob.ndim != 2 or prob.size == 0:
        return []
    mask = prob > thresh
    h, w = mask.shape
    pad = np.zeros((h, w + 2), np.int8)
    pad[:, 1:-1] = mask
    step = np.diff(pad, axis=1)
    rows, starts = np.nonzero(step == 1)
    _rows, ends = np.nonzero(step == -1)          # (bitiş dışta; koşular satır ve sütun sırasıyla gelir)
    n = int(rows.size)
    if n == 0 or n > 40000:
        return []                                  # yazı yok ya da harita gürültü dolu
    total = np.cumsum(prob, axis=1, dtype=np.float64)
    sums = total[rows, ends - 1] - np.where(starts > 0, total[rows, np.maximum(starts - 1, 0)], 0.0)
    r, s, e, p = rows.tolist(), starts.tolist(), ends.tolist(), sums.tolist()
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    first = np.searchsorted(rows, np.arange(h + 1)).tolist()
    for y in range(h - 1):
        i, i_end, j, j_end = first[y], first[y + 1], first[y + 1], first[y + 2]
        while i < i_end and j < j_end:
            if s[i] < e[j] and s[j] < e[i]:
                a, b = find(i), find(j)
                if a != b:
                    parent[b] = a
            if e[i] < e[j]:
                i += 1
            else:
                j += 1
    boxes: dict[int, list] = {}
    for i in range(n):
        k = find(i)
        box = boxes.get(k)
        if box is None:
            boxes[k] = [s[i], r[i], e[i], r[i] + 1, e[i] - s[i], p[i]]
        else:
            if s[i] < box[0]:
                box[0] = s[i]
            if e[i] > box[2]:
                box[2] = e[i]
            if r[i] + 1 > box[3]:
                box[3] = r[i] + 1
            box[4] += e[i] - s[i]
            box[5] += p[i]
    out = []
    for x0, y0, x1, y1, area, psum in boxes.values():
        bw, bh = x1 - x0, y1 - y0
        if bh < 3 or bw < 4 or area < 12:
            continue
        score = psum / area
        if score < min_score or area < 0.4 * bw * bh:
            continue
        out.append((float(x0), float(y0), float(x1), float(y1), float(score)))
    out.sort(key=lambda k: (k[1], k[0]))
    return out


def join_row_kernels(boxes: list[tuple], gap: float = JOIN_GAP) -> list[tuple]:
    """Aynı satırın yan yana çekirdeklerini (sözcükler arasında kopmuş) tek çekirdek yapar. Boşluk çekirdek boyunun
    gap katından büyükse ayrı yazılardır (yan yana iki düğme, iki sütun)."""
    items = sorted(boxes, key=lambda k: k[0])
    again = True
    while again:
        again = False
        for i in range(len(items)):
            a = items[i]
            for j in range(i + 1, len(items)):
                b = items[j]
                ah, bh = a[3] - a[1], b[3] - b[1]
                if min(a[3], b[3]) - max(a[1], b[1]) < 0.5 * min(ah, bh):
                    continue
                if max(ah, bh) > 1.6 * min(ah, bh):
                    continue                       # boyları başka: başka yazı (başlık ile yanındaki küçük etiket)
                if b[0] - a[2] > gap * max(ah, bh):
                    continue
                wa, wb = (a[2] - a[0]) * ah, (b[2] - b[0]) * bh
                score = (a[4] * wa + b[4] * wb) / max(1.0, wa + wb)
                items[i] = (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]), score)
                del items[j]
                again = True
                break
            if again:
                break
    items.sort(key=lambda k: (k[1], k[0]))
    return items


def grow(kernel: tuple, by: float) -> tuple[float, float, float, float]:
    """Çekirdek kutusunu her yana çekirdek boyunun by katı kadar büyütür: (x0, y0, x1, y1)."""
    x0, y0, x1, y1 = kernel[:4]
    d = by * (y1 - y0)
    return x0 - d, y0 - d, x1 + d, y1 + d


def text_box(kernel: tuple) -> tuple[float, float, float, float]:
    """Çekirdeğin yazısının kutusu (şerit bunun üstüne konur)."""
    return grow(kernel, TEXT_GROW)


def read_box(kernel: tuple) -> tuple[float, float, float, float]:
    """Çekirdeğin çevresinde bu satıra ait sayılan yer (yazı kutusundan biraz geniş). Okunacak kırpıntı bu değildir:
    o, yazı boyuna göre kurulur (screen_ocr.ScreenWorker._fit_found)."""
    return grow(kernel, READ_GROW)


class LineFinder:
    """Görüntü parçasındaki yazı satırlarının çekirdeklerini bulur. Aynı iş parçacığından kullanılmalı."""

    STRIDE = 32               # modelin girdi boyutları bunun katı olmalı
    MIN_HEIGHT = 128          # girdi en az bu kadar piksel boyunda (dar bantta model satırı parça parça buluyor)
    MAX_PIXELS = 1_200_000    # girdi en çok bu kadar piksel (daha büyüğü küçültülür)

    def __init__(self, path: Path | None = None, threads: int = 2):
        self.path = Path(path) if path else default_model_path()
        self.threads = max(1, int(threads))
        self.session = None
        self.input_name = ""
        self.error: str | None = None
        self._tried = False

    @property
    def available(self) -> bool:
        return self.session is not None

    def load(self) -> bool:
        """Modeli yükler (bir kez denenir). Olmazsa error dolar, bulucu kullanılmaz."""
        if self._tried:
            return self.session is not None
        self._tried = True
        t0 = time.monotonic()
        try:
            import onnxruntime as ort
            data = self.path.read_bytes()          # dosya yolunda Türkçe harf olsa da okunur
            so = ort.SessionOptions()
            so.intra_op_num_threads = self.threads
            so.inter_op_num_threads = 1
            so.log_severity_level = 3
            try:   # boştayken işlemciyi döndürerek bekleme (oyuna yer kalsın)
                so.add_session_config_entry("session.intra_op.allow_spinning", "0")
            except Exception:
                pass
            session = ort.InferenceSession(data, so, providers=["CPUExecutionProvider"])
            self.input_name = session.get_inputs()[0].name
            self.session = session
            log.info("Satır bulucu hazır: %s (%d iş parçacığı, %.0f ms)", self.path.name, self.threads,
                     (time.monotonic() - t0) * 1000)
            return True
        except Exception as exc:
            self.error = str(exc)
            log.warning("Satır bulucu açılamadı (%s): satırların yeri yalnızca Windows OCR'dan alınacak", exc)
            return False

    def layout(self, cw: int, ch: int, scale: float) -> tuple[float, int, int, int, int, int]:
        """Bu boydaki kırpıntı modele nasıl girer: (ölçek, küçültülmüş en, boy, girdi eni, girdi boyu, üst boşluk).

        Kırpıntı en-boy oranı bozulmadan küçültülür, STRIDE'ın katı olan bir tuvalin içine konur (yanı ve altı siyah
        dolgu). Tuval en az MIN_HEIGHT boyundadır ve kırpıntı dikeyde ortalanır: bir kayıtta
        bölgenin üst kenarındaki satır 64 piksellik girdide üç parça bulundu, 128 piksellikte tek parça."""
        scale = max(0.05, min(1.0, float(scale)))
        area = cw * ch * scale * scale
        if area > self.MAX_PIXELS:
            scale *= (self.MAX_PIXELS / area) ** 0.5
        w0, h0 = max(8, int(round(cw * scale))), max(8, int(round(ch * scale)))
        tw = -(-w0 // self.STRIDE) * self.STRIDE
        th = max(self.MIN_HEIGHT, -(-h0 // self.STRIDE) * self.STRIDE)
        return scale, w0, h0, tw, th, (th - h0) // 2

    def input_size(self, cw: int, ch: int, scale: float) -> tuple[int, int]:
        """Bu boydaki kırpıntı bu ölçekle modele hangi boyda girer (en, boy)?"""
        return self.layout(cw, ch, scale)[3:5]

    def probability(self, crop: np.ndarray, scale: float) -> tuple[np.ndarray, float, int] | None:
        """Kırpıntının (y, x, 3|4; BGR sıralı) çekirdek olasılık haritası: (harita, kullanılan ölçek, üst boşluk).
        Haritanın (x, y) pikseli kırpıntının (x / ölçek, (y - üst boşluk) / ölçek) pikselidir."""
        if self.session is None or crop is None or crop.ndim != 3 or crop.shape[0] < 8 or crop.shape[1] < 8:
            return None
        from PIL import Image
        ch, cw = crop.shape[:2]
        scale, w0, h0, tw, th, top = self.layout(cw, ch, scale)
        img = Image.fromarray(np.ascontiguousarray(crop[..., :3]))
        small = np.asarray(img.resize((w0, h0), Image.BILINEAR), dtype=np.float32)
        small *= 1.0 / 127.5
        small -= 1.0
        canvas = np.full((1, 3, th, tw), -1.0, dtype=np.float32)
        canvas[0, :, top:top + h0, :w0] = small.transpose(2, 0, 1)
        out = self.session.run(None, {self.input_name: canvas})[0]
        return np.asarray(out).reshape(out.shape[-2], out.shape[-1]), w0 / float(cw), top

    def find(self, crop: np.ndarray, scale: float) -> list[tuple]:
        """Kırpıntıdaki satır çekirdekleri: [(x0, y0, x1, y1, puan)], KIRPINTININ pikselinde (yukarıdan aşağı, soldan
        sağa). Yazı yoksa ya da bulucu kapalıysa boş liste."""
        found = self.probability(crop, scale)
        if found is None:
            return []
        prob, used, top = found
        ch, cw = crop.shape[:2]
        out = []
        for x0, y0, x1, y1, score in join_row_kernels(kernels(prob)):
            x0, x1 = x0 / used, min(float(cw), x1 / used)
            y0, y1 = max(0.0, (y0 - top) / used), min(float(ch), (y1 - top) / used)
            if x1 - x0 >= 2 and y1 - y0 >= 2:
                out.append((x0, y0, x1, y1, score))
        return out
