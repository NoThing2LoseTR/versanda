"""Canlı çevirinin "kara kutu" kaydı: her bakışta okuyucunun gördüğü ve yaptığı, küçük bir dosyada.

Neden: günlükteki yarım dakikalık özetlerden ve tek tek okumaların görüntülerinden (tanı kaydı) bir kutunun neden geç
çevrildiği anlaşılamaz. Bu kayıtla okuyucunun kararları gerçek veriyle, bakış bakış yeniden oynatılabilir.

Ne yazılır (yalnızca ⚙ > "Tanı kaydı tut" açıkken, 'tani' klasörüne):
- her bakışta, ekranın 64 piksellik kareleri için birkaç küçük sayı (ne kadar değişti, kaç yazı pikseli belirdi,
  içeriğin 8 bitlik bir özeti): ekran görüntüsünün kendisi DEĞİL;
- okuyucunun o bakışta yaptıkları: hangi yeri neden okudu, ne kadar sürdü, hangi yazıları buldu, hangi şeritleri
  koydu/kaldırdı. Yazılar ekrandaki oyun yazılarıdır (tanı kaydındaki json dosyalarındakilerle aynı); ayarlar
  buraya yazılmaz.

Biçim: dört dosya sırayla doldurulur (kayit_1.bin ... kayit_4.bin; her biri SPAN_S saniye), yani diskte hep son
6-8 dakika durur (dosya başına birkaç MB). Dosya: MAGIC, ardından kayıtlar. Kayıt: 4 bayt uzunluk (küçük uçlu) +
zlib ile sıkıştırılmış yük. Yük: 4 bayt json uzunluğu + json (utf-8) + dizilerin baytları (json'daki "diziler"
sırasıyla; her biri kare sayısı kadar eleman). İlk kaydın json'u dosya başlığıdır ("baslik": sürüm, ekran,
ayarlar). Olaylar: [tür, an (time.monotonic), ayrıntılar]."""
from __future__ import annotations

import json
import logging
import struct
import time
import zlib
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

MAGIC = b"OCKAYIT1\n"
SPAN_S = 120.0          # bir dosyanın kapsadığı süre
NAMES = ("kayit_1.bin", "kayit_2.bin", "kayit_3.bin", "kayit_4.bin")
MAX_EVENTS = 400        # bir bakışta yazılacak en çok olay (taşarsa gerisi sayılır, yazılmaz)
TEXT_MAX = 200          # olaylardaki yazıların en çok bu kadar harfi yazılır (80 iken iki satırlı altyazının
#                         sonu kayıtta görünmüyordu, ikinci satırın okunup okunmadığı anlaşılamıyordu)


def clip(text: str) -> str:
    text = str(text or "")
    return text if len(text) <= TEXT_MAX else text[:TEXT_MAX - 1] + "…"


class TickRecorder:
    """Bakış bakış kayıt. Hata olursa sessizce kapanır (tanı aracı canlı çeviriyi bozmasın)."""

    def __init__(self, folder: Path, header: dict | None = None):
        self.folder = Path(folder)
        self.header = dict(header or {})
        self.ok = True
        self._fh = None
        self._index = -1
        self._file_t0 = 0.0
        self._open: dict | None = None      # yazılmayı bekleyen bakış: {"t", "w", "olay", "diziler", "ek"}
        self._dropped = 0
        self._pending: list = []            # bakışlar arasında (çeviri gelince) olan olaylar
        self._prev: dict[str, np.ndarray] = {}
        self.fresh_file = False             # açık bakış yeni bir dosyanın ilk bakışı mı (anahtar haritalar istenir)
        # Program yeniden açıldıysa önceki oturumun en yeni dosyasından sonrakiyle sürdürülür: en eski kayıt silinir,
        # az önceki oturum durur (iki deneme arasında programı kapatılıp açılırsa ilkinin kaydı kaybolmasın).
        try:
            old = [(f.stat().st_mtime, i) for i, f in enumerate(self.folder / n for n in NAMES) if f.exists()]
            if old:
                self._index = max(old)[1]
        except OSError:
            pass

    # --- dosya ---------------------------------------------------------------------------------------------------
    def _rotate(self, now: float) -> None:
        if self._fh is not None:
            self._fh.close()
        self._index = (self._index + 1) % len(NAMES)
        self.folder.mkdir(exist_ok=True)
        self._fh = open(self.folder / NAMES[self._index], "wb")
        self._fh.write(MAGIC)
        self._file_t0 = now
        self._prev = {}
        self.fresh_file = True
        head = dict(self.header, baslik=True, t=round(now, 3), w=round(time.time(), 3),
                    saat=time.strftime("%Y-%m-%d %H:%M:%S"))
        self._write(head, [])

    def _write(self, meta: dict, arrays: list[tuple[str, np.ndarray]]) -> None:
        meta = dict(meta, diziler=[[name, arr.dtype.str, bool(delta)] for name, arr, delta in arrays])
        blob = json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        payload = struct.pack("<I", len(blob)) + blob + b"".join(arr.tobytes() for _n, arr, _d in arrays)
        packed = zlib.compress(payload, 1)
        self._fh.write(struct.pack("<I", len(packed)) + packed)
        self._fh.flush()

    # --- kayıt ---------------------------------------------------------------------------------------------------
    def tick(self, t: float) -> None:
        """Yeni bakış başlar; önceki bakış (ve o arada biriken olaylar) dosyaya yazılır."""
        if not self.ok:
            return
        try:
            self._flush()
            if self._fh is None or t - self._file_t0 >= SPAN_S:
                self._rotate(t)
            self._open = {"t": round(t, 4), "w": round(time.time(), 3), "olay": self._pending, "diziler": {},
                          "ek": {}}
            self._pending = []
            self._dropped = 0
        except Exception:
            self._fail()

    def note(self, kind: str, **data) -> None:
        """Bir olay (bakışın içinde ya da iki bakış arasında: sonuncusu önceki bakışın kaydına, kendi anıyla girer)."""
        if not self.ok:
            return
        target = self._open["olay"] if self._open is not None else self._pending
        if len(target) >= MAX_EVENTS:
            self._dropped += 1
            return
        target.append([kind, round(time.monotonic(), 4), data])

    def arrays(self, **named: np.ndarray) -> None:
        """Bu bakışın kare haritaları (hepsi aynı biçimde: satır x sütun)."""
        if self.ok and self._open is not None:
            self._open["diziler"].update(named)

    def scalar(self, **named) -> None:
        """Bu bakışın tek tek sayıları/yazıları (json'a girer)."""
        if self.ok and self._open is not None:
            self._open["ek"].update(named)

    def _flush(self) -> None:
        rec, self._open = self._open, None
        if rec is None or self._fh is None:
            return
        self.fresh_file = False
        arrays = []
        shape = None
        for name, arr in rec["diziler"].items():
            arr = np.ascontiguousarray(arr)
            shape = list(arr.shape)
            prev = self._prev.get(name)
            delta = name == "iz" and prev is not None and prev.shape == arr.shape
            self._prev[name] = arr
            arrays.append((name, np.bitwise_xor(arr, prev) if delta else arr, delta))
        meta = dict(rec["ek"], t=rec["t"], w=rec["w"], olay=rec["olay"])
        if shape is not None:
            meta["sekil"] = shape
        if self._dropped:
            meta["yazilmayan_olay"] = self._dropped
        self._write(meta, arrays)

    def flush(self) -> None:
        """Yazılmayı bekleyen bakışı hemen yazar (canlı çeviri kapanırken: son bakış bellekte kalmasın)."""
        if not self.ok:
            return
        try:
            self._flush()
        except Exception:
            self._fail()

    def close(self) -> None:
        try:
            if self.ok:
                self._flush()
        except Exception:
            self._fail()
        finally:
            if self._fh is not None:
                try:
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None

    def _fail(self) -> None:
        self.ok = False
        log.debug("Kara kutu kaydı yazılamadı; kapatıldı", exc_info=True)
        try:
            if self._fh is not None:
                self._fh.close()
        except OSError:
            pass
        self._fh = None


def quantize(values: np.ndarray, scale: float) -> np.ndarray:
    """Kare haritasını 0-255'e sığdırır (değer x scale, yuvarlanmış, 255'te kesilmiş)."""
    return np.minimum(np.rint(np.asarray(values, dtype=np.float32) * scale), 255).astype(np.uint8)


def tile_signature(thumb: np.ndarray, ny: int, nx: int, k: int) -> np.ndarray:
    """Her karenin içeriğinin 8 bitlik özeti: içerik aynıysa özet aynıdır (sabit arayüzde piksel piksel aynı);
    farklı içerik büyük olasılıkla (255/256) farklı özet verir. Görüntü geri çıkarılamaz."""
    th, tw = thumb.shape
    pad = np.zeros((ny * k, nx * k), np.uint32)
    pad[:th, :tw] = thumb
    blocks = pad.reshape(ny, k, nx, k)
    s1 = blocks.sum(axis=(1, 3), dtype=np.uint32)
    s2 = (blocks * blocks).sum(axis=(1, 3), dtype=np.uint32)
    h = s1 * np.uint32(31) + (s2 >> np.uint32(3))
    h ^= h >> np.uint32(11)
    return ((h ^ (h >> np.uint32(8))) & np.uint32(0xFF)).astype(np.uint8)


def read_file(path) -> list[tuple[dict, dict[str, np.ndarray]]]:
    """Kayıt dosyasını okur: [(json, {dizi adı: dizi})]. Farkla yazılmış diziler ("iz") geri toplanır. Yarım kalmış son
    kayıt atlanır. (Güvenilmeyen dosya için de uygundur: yalnızca zlib, json ve numpy.frombuffer kullanılır.)"""
    data = Path(path).read_bytes()
    if not data.startswith(MAGIC):
        raise ValueError("kayıt dosyası değil")
    out = []
    pos = len(MAGIC)
    prev: dict[str, np.ndarray] = {}
    while pos + 4 <= len(data):
        (size,) = struct.unpack_from("<I", data, pos)
        pos += 4
        if size <= 0 or pos + size > len(data):
            break
        try:
            payload = zlib.decompress(data[pos:pos + size])
        except zlib.error:
            break
        pos += size
        (jn,) = struct.unpack_from("<I", payload, 0)
        meta = json.loads(payload[4:4 + jn].decode("utf-8"))
        arrays: dict[str, np.ndarray] = {}
        at = 4 + jn
        shape = meta.get("sekil")
        for name, dtype, delta in meta.get("diziler", []):
            if not shape:
                break
            dt = np.dtype(dtype)
            if dt.kind != "u" or dt.itemsize > 2:
                raise ValueError("beklenmeyen dizi türü")
            count = int(shape[0]) * int(shape[1])
            arr = np.frombuffer(payload, dtype=dt, count=count, offset=at).reshape(int(shape[0]), int(shape[1])).copy()
            at += count * dt.itemsize
            if delta and name in prev and prev[name].shape == arr.shape:
                arr = np.bitwise_xor(arr, prev[name])
            prev[name] = arr
            arrays[name] = arr
        out.append((meta, arrays))
    return out
