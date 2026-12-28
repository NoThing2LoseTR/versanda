"""FPS deneyi: canlı çeviri açılınca oyunun FPS sayacı neden düşüyor, hangi yakalama yöntemi düşürmüyor?

Canlı çeviri açıkken üç şey değişir:

  1. oyunun üstünde saydam, tam ekran bir pencere durur (çeviri şeritleri buna çizilir),
  2. o pencere ekran görüntülerinden gizlenir (kendi şeridimizi okumayalım diye),
  3. bir "masaüstü çoğaltma" (DXGI) oturumu açık kalır (ekran görüntüsü bununla alınır).

Bu üçü ayrı ayrı ve birlikte, başka yakalama yöntemleriyle (GDI, WGC) yan yana denenir; her adımda oyunun FPS
sayacına bakılır. Oyunun penceresine saniyede kaç kare geldiği ayrıca WGC ile SAYILIR: sayaç düşükken kare sayısı aynı
kalıyorsa düşüş yalnızca sayaçtadır.

Kullanıcı o sırada sayacı videoya çeker; program da her adımın sonunda sayacın olduğu köşenin küçük bir görüntüsünü
'tani' klasörüne kaydeder ve adımın ölçülerini günlüğe yazar. Adımların süresi sabittir: pencerenin kapalı olduğu
adımlarda ekranda hiçbir işaret olmaz (işaret koymak ölçülen şeyi değiştirirdi); videodaki zaman, baştaki geri sayımın
bittiği andan sayılır ve günlükteki saatlerle eşlenir.

ÖLÇÜLEN (4K, DLSS Kare Üretimi açık bir oyunda; sayacın gösterdiği FPS):

    hiçbir şey açık değil ........................ 111-113
    pencere + DXGI ............................... 59        ekrana gelen kare 99/sn
    pencere gizlenmeden + DXGI ................... 60
    pencere + GDI ................................ 103-104   bakış başına 53 ms
    pencere + WGC (ekran) ........................ 103-105   bakış başına 16 ms
    pencere + WGC (yalnızca oyunun penceresi) .... 103-104   bakış başına 17 ms

  Düşüş yalnızca pencere DXGI masaüstü çoğaltmayla birlikteyken oluyor; gizleme suçlu değil. Sayaç 59 gösterirken de
  oyunun penceresine saniyede ~99 kare geliyordu (tek başına 110): gerçek kayıp ~%10, sayaç o durumda yanlış ölçüyor.
  Bu yüzden canlı çeviri ekranı WGC ile yakalar (bkz. yakala_wgc.py).

Her adım kendi içinde korunur (biri hata verirse ötekiler sürer; WGC ayrı süreçte çalışır), sonunda her şey eski
hâline döner (pencere, ekran kartı önceliği, yakalama oturumları, yardımcı süreçler).
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import onde

log = logging.getLogger(__name__)

STEP_S = 7.0            # bir adımın süresi (FPS sayacı ~2 sn'de oturuyor: geriye 4-5 temiz saniye kalır)
COUNTDOWN_S = 10        # başlamadan önce: kullanıcı oyuna dönsün, telefonu hazırlasın
FRONT_WAIT_S = 20       # geri sayım bitince oyun önde değilse en çok bu kadar daha beklenir; sonra başlamaz
FRONT_READY_S = 3.0     # ... oyun öne gelince başlamadan önceki süre (oyun kendine gelsin)
END_S = 3.0             # "bitti" yazısının ekranda kalma süresi
SETTLE_S = 2.0          # adımın başında ölçülere katılmayan süre (geçiş)
WGC_TAIL_S = 1.2        # WGC süreci yakalamayı adım bitmeden bu kadar önce bırakır (sonucunu yazmaya vakit kalsın)
WGC_DIR = "wgc_paketleri"     # kur.bat'ın WGC paketlerini koyduğu klasör (programın kendi paketlerine karışmaz)
CORNERS = ("sag_ust", "sol_ust", "sag_alt", "sol_alt")
CREATE_NO_WINDOW = 0x08000000


@dataclass(frozen=True)
class Step:
    key: str                     # dosya adlarında ve günlükte kısa ad
    title: str                   # günlükte ve yan pencerede görünen açıklama
    capture: str = ""            # bu süreçte yakalama: "" | "dxgi" | "dxgi_tut" | "dxgi_ackapa" | "gdi"
    rate: float = 0.0            # saniyedeki bakış (bu süreçteki yakalama ve yardımcı süreç için)
    window: bool = False         # çeviri penceresi açık mı
    excluded: bool = True        # pencere ekran görüntülerinden gizli mi
    label: str = ""              # pencere açıkken ekrana çizilen etiket (videoda adımı tanımak için)
    gpu_low: bool | None = None  # ekran kartı önceliği: None ayardaki gibi, True normalin altı, False normal
    wgc_min_ms: int = 0          # WGC: Windows en çok bu aralıkla kare versin (0: her kare)
    child: str = ""              # yardımcı süreçte WGC: "" | "ekran" (ekranı yakalar) | "pencere" (oyunun
    #                              penceresini yakalar) | "say" (oyunun penceresine gelen kareleri sayar)


PLAN_NO = 2             # deneyin kaçıncı düzeni (günlükte yazılır)


def plan(wgc: bool, low_default: bool = True) -> list[Step]:
    """Deneyin adımları. wgc: WGC paketleri kurulu mu (değilse o adımlar atlanır); low_default kullanılmıyor."""
    steps = [Step("temel", "Hiçbir şey açık değil (karşılaştırma)")]
    if wgc:
        steps.append(Step("say", "Oyunun penceresine gelen kareler sayılıyor (WGC), başka hiçbir şey açık değil",
                          child="say"))
    steps.append(Step("canli", "Pencere + ekran yakalama (DXGI): canlı çevirinin bugünkü hâli", capture="dxgi",
                      rate=10, window=True, label="FPS deneyi 2 · A"))
    if wgc:
        steps.append(Step("canli_say", "Canlı çevirinin bugünkü hâli + oyunun penceresine gelen kareler sayılıyor",
                          capture="dxgi", rate=10, window=True, label="FPS deneyi 2 · B", child="say"))
    steps += [
        Step("gizlemesiz_dxgi", "Pencere ekran görüntülerinden GİZLENMEDEN + ekran yakalama (DXGI)", capture="dxgi",
             rate=10, window=True, excluded=False, label="FPS deneyi 2 · C"),
        Step("pencere_gdi", "Pencere + ekran yakalama (GDI), saniyede 5 bakış", capture="gdi", rate=5, window=True,
             label="FPS deneyi 2 · D"),
    ]
    if wgc:
        steps += [
            Step("pencere_wgc", "Pencere + ekran yakalama (WGC)", rate=10, window=True, label="FPS deneyi 2 · E",
                 child="ekran"),
            Step("gizlemesiz_wgc", "Pencere ekran görüntülerinden GİZLENMEDEN + ekran yakalama (WGC)", rate=10,
                 window=True, excluded=False, label="FPS deneyi 2 · F", child="ekran"),
            Step("pencere_wgcp", "Pencere (gizlenmeden) + yalnızca oyunun penceresini yakalama (WGC)", rate=10,
                 window=True, excluded=False, label="FPS deneyi 2 · G", child="pencere"),
        ]
    steps.append(Step("temel2", "Hiçbir şey açık değil (son karşılaştırma)"))
    return steps


COUNT_NAMES = {"say": "başka hiçbir şey açık değilken", "canli_say": "canlı çevirinin bugünkü hâli açıkken"}


def count_summary(results) -> str:
    """Deney bitince yan pencereye yazılan satır: oyunun penceresine saniyede gelen kare (WGC ile sayılan), adım
    adım. Sayım yapılamadıysa nedenini söyler; sayım adımı yoksa boş. Yorum katmaz: FPS sayacının o adımlarda ne
    gösterdiği videodan ve köşe görüntülerinden okunur."""
    parts, errors = [], []
    for rec in results or []:
        name = COUNT_NAMES.get(rec.get("key"))
        if name is None:
            continue
        got = rec.get("yardimci") or {}
        if got.get("kare_sn") is not None:
            parts.append(f"{name} {got['kare_sn']:.0f}")
        else:
            errors.append(f"{name}: {got.get('hata') or 'sonuç yok'}")
    if not parts and not errors:
        return ""
    text = ""
    if parts:
        text = "Oyunun penceresine saniyede gelen kare (program saydı): " + ", ".join(parts) + "."
    if errors:
        text += (" " if text else "") + "Sayılamadı — " + "; ".join(errors) + "."
    return text


def wgc_available(app_dir) -> bool:
    """WGC adımı için gereken paketler kurulu mu (kur.bat → kurulum.py 'wgc' adımı)."""
    try:
        return (Path(app_dir) / WGC_DIR / "winrt" / "windows" / "graphics" / "capture").is_dir()
    except OSError:
        return False


def corner_rect(rect, corner: str = "sag_ust") -> tuple[int, int, int, int]:
    """Oyun ekranının bir köşesi (FPS sayacının durduğu yer): genişliğin %30'u × yüksekliğin %6'sı, en az 480×72.

    Önceden genişliğin %10'uydu (2560 piksellik ekranda 256): bir ekran
    kartı yazılımı sayaçları tek satıra yazıyordu ("FPS .. | GPU .. | CPU .. | LAT .."), FPS sayısı görüntünün
    dışında kaldı."""
    x, y, w, h = (int(v) for v in rect)
    cw, ch = min(w, max(480, w * 3 // 10)), min(h, max(72, h * 3 // 50))
    left = x if corner in ("sol_ust", "sol_alt") else x + w - cw
    top = y if corner in ("sag_ust", "sol_ust") else y + h - ch
    return left, top, cw, ch


MOSAIC_ORDER = (("sol_ust", "sag_ust"), ("sol_alt", "sag_alt"))    # ekrandaki yerleşimiyle
MOSAIC_GAP = 6


def mosaic(parts: dict):
    """Dört köşenin görüntüsünü (BGRA dizileri; ad → dizi) ekrandaki yerleşimiyle tek RGB görüntüde
    birleştirir: sayaç hangi köşede olursa olsun görünsün, köşeyi kimse seçmek zorunda kalmasın."""
    import numpy as np
    cw = max(int(a.shape[1]) for a in parts.values())
    ch = max(int(a.shape[0]) for a in parts.values())
    out = np.full((2 * ch + MOSAIC_GAP, 2 * cw + MOSAIC_GAP, 3), 48, np.uint8)
    for row, names in enumerate(MOSAIC_ORDER):
        for col, name in enumerate(names):
            a = parts.get(name)
            if a is None:
                continue
            h, w = int(a.shape[0]), int(a.shape[1])
            top = row * (ch + MOSAIC_GAP) + (ch - h if row else 0)
            left = col * (cw + MOSAIC_GAP) + (cw - w if col else 0)
            out[top:top + h, left:left + w] = a[..., 2::-1]
    return out


class WgcChild:
    """WGC adımını ayrı süreçte çalıştırır (deney_wgc.py). Neden ayrı süreç: WGC yolu (dxcam'ın "winrt" arka ucu ve
    onun paketleri) bu programda hiç kullanılmadı ve denenemedi; çökerse yalnızca o süreç gider. Süreç deneyin
    başında açılır (kitaplıklar yüklensin), adımı gelince "başla" dosyası oluşturulur (içinde oyunun pencere
    numarası), ölçülerini sonuç dosyasına yazar (program konsolsuz pythonw ile çalışır: standart giriş/çıkışa
    güvenilmez). mode: "ekran" | "pencere" | "say" (bkz. Step.child)."""

    def __init__(self, app_dir, rate: float, seconds: float, min_ms: int = 0, folder=None, key: str = "wgc",
                 mode: str = "ekran", popen=subprocess.Popen, clock=time.monotonic, sleep=time.sleep):
        self.app_dir = Path(app_dir)
        self.folder = Path(folder) if folder else self.app_dir
        self.mode = mode
        self.go_path = self.folder / f"deney_{key}.basla"
        self.result_path = self.folder / f"deney_{key}.json"
        self.args = [sys.executable, "-m", "oyun_cevirmeni.deney_wgc", mode, f"{rate:g}", f"{seconds:g}",
                     str(int(min_ms)), str(self.go_path), str(self.result_path)]
        self._popen, self.clock, self.sleep = popen, clock, sleep
        self.proc = None
        self.error = ""

    def _remove_files(self) -> None:
        for path in (self.go_path, Path(str(self.go_path) + ".yaz"), self.result_path,
                     Path(str(self.result_path) + ".yaz")):
            try:
                path.unlink()
            except OSError:
                pass

    def start(self) -> bool:
        try:
            self.folder.mkdir(exist_ok=True)
            self._remove_files()                 # (önceki deneyden kalan işaret süreci erken başlatmasın)
            self.proc = self._popen(
                self.args, cwd=str(self.app_dir), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0)
            return True
        except Exception as exc:  # noqa: BLE001 — deneyin bir adımı; ötekiler sürmeli
            self.error = f"başlatılamadı: {exc}"
            self.proc = None
            return False

    def go(self, hwnd: int = 0) -> bool:
        """Süreç yakalamaya başlasın. hwnd: oyunun penceresi ("pencere" ve "say" için; bilinmiyorsa 0)."""
        if self.proc is None:
            return False
        try:
            tmp = Path(str(self.go_path) + ".yaz")       # (süreç yarım yazılmış dosyayı okumasın)
            tmp.write_text(str(int(hwnd or 0)), encoding="ascii")
            os.replace(tmp, self.go_path)
            return True
        except OSError as exc:
            self.error = f"başla işareti yazılamadı: {exc}"
            return False

    def result(self, timeout: float = 2.5) -> dict:
        """Sürecin sonuç dosyasına yazdığı ölçüler. Süre dolduysa ya da süreç sonuçsuz bittiyse {"hata": ...}."""
        if self.proc is None:
            return {"hata": self.error or "süreç yok"}
        deadline = self.clock() + timeout
        while True:
            if self.result_path.exists():
                try:
                    data = json.loads(self.result_path.read_text(encoding="utf-8"))
                    return data if isinstance(data, dict) else {"hata": "sonuç dosyası bozuk"}
                except (OSError, ValueError) as exc:
                    return {"hata": f"sonuç okunamadı: {exc}"}
            code = self.proc.poll()
            if code is not None and not self.result_path.exists():
                return {"hata": self.error or f"süreç sonuç yazmadan bitti (çıkış kodu {code})"}
            if self.clock() >= deadline:
                return {"hata": "süreç zamanında bitmedi"}
            self.sleep(0.02)

    def kill(self) -> None:
        proc, self.proc = self.proc, None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=2)
            except Exception:
                log.debug("FPS deneyi: yardımcı süreç kapatılamadı", exc_info=True)
        self._remove_files()


class Experiment(threading.Thread):
    """Deneyi yürüten iş parçacığı. Dışarıyla bağlantıları çağrılarla kurulur (uygulama gerçeklerini, testler
    sahtelerini verir):

      show(visible, label, excluded)  çeviri penceresini açar/kapatır (visible None: olağan hâline döner)
      set_gpu_priority(low) -> bool   programın ekran kartı önceliği
      make_grabber(kind)              "dxgi" | "dxgi_tut" | "gdi" için ScreenGrabber benzeri nesne
      say(text)                       yan pencereye bir satır
      perf                            PerfMonitor (add_listener/remove_listener) ya da None
      foreground() -> str             öndeki pencerenin programı (oyun mu önde, günlükten görülsün) ya da None
      thread_setup()                  deney iş parçacığının başında çağrılır (canlı çevirinin iş parçacığıyla aynı
                                      öncelik: aynı koşullar ölçülsün) ya da None
      window_state() -> (açık, gizli) çeviri penceresinin gerçek durumu (istenen oldu mu, günlükten görülsün) ya da None
      front_window() -> int           öndeki pencerenin numarası (oyunun penceresi: WGC onu yakalar/sayar) ya da None
      on_done(results, cancelled)     bitince (iptalde de) çağrılır
    """

    def __init__(self, *, rect, steps: list[Step], show, set_gpu_priority, make_grabber, say, perf=None,
                 on_done=None, app_dir=None, low_default: bool = True, step_s: float = STEP_S,
                 countdown_s: int = COUNTDOWN_S, corner: str = "sag_ust", folder=None, wgc_factory=WgcChild,
                 clock=time.monotonic, wall=time.time, pause=None, foreground=None, thread_setup=None,
                 window_state=None, front_window=None):
        super().__init__(name="fps-deneyi", daemon=True)
        self.rect = tuple(int(v) for v in rect)
        self.steps = list(steps)
        self.show, self.set_gpu_priority, self.make_grabber, self.say = show, set_gpu_priority, make_grabber, say
        self.perf, self.on_done, self.foreground, self.thread_setup = perf, on_done, foreground, thread_setup
        self.window_state = window_state
        self.front_window = front_window
        self._front = None                   # son yazılan öndeki program (değişince yeniden yazılır)
        self.own_name = os.path.basename(sys.executable or "").lower()   # bu programın süreç adı (pythonw.exe)
        self._warned_front = False
        self.no_game = False                 # oyun öne gelmediği için deney hiç başlamadı
        self.app_dir = Path(app_dir) if app_dir else None
        self.low_default = bool(low_default)
        self.step_s = max(1.0, float(step_s))
        self.countdown_s = max(0, int(countdown_s))
        self.corner = corner if corner in CORNERS else "sag_ust"
        self.folder = Path(folder) if folder else None
        self.wgc_factory = wgc_factory
        self.clock, self.wall = clock, wall
        self.cancel = threading.Event()
        self._pause = pause or self.cancel.wait      # (testler sahte saatle bekletir)
        self.results: list[dict] = []
        self.stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(wall()))
        self._samples: list[tuple[float, dict, dict, float]] = []
        self._lock = threading.Lock()
        self._grabbers: list = []            # o anki adımın açtığı yakalayıcılar (adım bitince kapatılır)
        self._children: dict[str, WgcChild] = {}
        self._gdi = None                     # köşe görüntüsü için (her adımda aynı nesne)

    # --- yardımcılar ------------------------------------------------------------------------------------------
    def duration(self) -> float:
        return self.countdown_s + len(self.steps) * self.step_s + END_S

    def _wait(self, until: float) -> bool:
        """until anına kadar bekler; iptal edilirse False."""
        while True:
            left = until - self.clock()
            if left <= 0:
                return not self.cancel.is_set()
            self._pause(min(left, 0.2))
            if self.cancel.is_set():
                return False

    def _on_sample(self, wall: float, values: dict, others: dict, dt: float) -> None:
        with self._lock:
            self._samples.append((wall, values, others, dt))

    def _grabber(self, kind: str):
        """Adım için yeni bir yakalayıcı (her adım kendi oturumunu açar: birinin hatası ötekine taşınmaz)."""
        grabber = self.make_grabber(kind)
        self._grabbers.append(grabber)
        return grabber

    @staticmethod
    def _close(grabber) -> None:
        try:
            (getattr(grabber, "close", None) or grabber.release)()
        except Exception:
            log.debug("FPS deneyi: yakalama kapatılamadı", exc_info=True)

    @staticmethod
    def _close_session(grabber) -> None:
        """Yalnızca yakalama oturumunu kapatır (yakalayıcı bir sonraki bakışta yenisini açar)."""
        try:
            grabber.release()
        except Exception:
            log.debug("FPS deneyi: yakalama oturumu kapatılamadı", exc_info=True)

    def _release_grabbers(self) -> None:
        grabbers, self._grabbers = self._grabbers, []
        for grabber in grabbers:
            self._close(grabber)

    # --- adım -------------------------------------------------------------------------------------------------
    def _capture(self, step: Step, end: float, shot=None) -> dict:
        """Adım boyunca step.rate sıklığında ekran görüntüsü alır; ölçüleri döndürür.
        shot: (an, işlev): o an gelince işlev bir kez çağrılır (köşe görüntüsü yakalama sürerken alınsın)."""
        kind = "dxgi" if step.capture == "dxgi_ackapa" else step.capture
        # bakis: bütün bakışlar; olculen: süresi ortalamaya katılanlar (oturumu açan ilk bakış hariç)
        out = {"bakis": 0, "olculen": 0, "yeni_kare": 0, "ms": 0.0, "en_uzun_ms": 0.0, "islemci_ms": 0.0,
               "ilk_ms": [], "hata": "", "hata_sayisi": 0, "arka_uc": "", "tutma": None, "ekran_kare": None}
        try:
            grabber = self._grabber(kind)
        except Exception as exc:  # noqa: BLE001
            out["hata"] = f"yakalama kurulamadı: {exc}"
            self._wait(end)
            return out
        x, y, w, h = self.rect
        period = 1.0 / max(0.1, step.rate)
        counters = getattr(grabber, "frame_counters", lambda: None)
        before = None
        started = next_t = self.clock()
        while not self.cancel.is_set():
            now = self.clock()
            if now >= end - 0.05:
                break
            if shot is not None and now >= shot[0]:
                call, shot = shot[1], None
                call()
                continue
            if now < next_t:
                until = min(next_t, end) if shot is None else min(next_t, end, shot[0])
                self._pause(min(max(until - now, 0.001), 0.2))
                continue
            t, c = self.clock(), time.thread_time()
            reopen = step.capture == "dxgi_ackapa"
            try:
                arr = grabber.grab_array(x, y, w, h, fresh_only=out["bakis"] > 0 and not reopen)
            except Exception as exc:  # noqa: BLE001
                arr = None
                out["hata_sayisi"] += 1
                out["hata"] = str(exc)
                if out["hata_sayisi"] >= 5:      # sürekli hata: adımı boşuna zorlamayalım
                    break
            took = (self.clock() - t) * 1000.0
            out["bakis"] += 1
            out["yeni_kare"] += arr is not None
            if out["bakis"] == 1 and not reopen:
                # İlk bakış yakalama oturumunu da açar (onlarca ms): ortalamaya ve "en uzun"a katılmaz
                out["acilis_ms"] = took
            else:
                out["olculen"] += 1
                out["ms"] += took
                out["en_uzun_ms"] = max(out["en_uzun_ms"], took)
                out["islemci_ms"] += (time.thread_time() - c) * 1000.0
                if t - started < SETTLE_S:
                    out["ilk_ms"].append(took)
            if before is None:
                before = (counters(), self.clock())      # (ilk yakalama oturumu açar: sayım ondan sonra başlar)
            if step.capture == "dxgi_ackapa":
                self._close_session(grabber)
            next_t = max(next_t + period, self.clock())  # (geride kaldıysa bakışlar yığılmasın)
        out["arka_uc"] = str(getattr(grabber, "last_backend", "") or "")
        out["tutma"] = getattr(grabber, "hold_active", None)
        try:
            after = counters()
            if before and before[0] and after and step.capture != "dxgi_ackapa":
                span = self.clock() - before[1]
                if span > 0.5:
                    out["ekran_kare"] = (after[0] - before[0][0]) / span
        except Exception:
            log.debug("FPS deneyi: ekrana gelen kare sayılamadı", exc_info=True)
        self._wait(end)
        return out

    def _window_note(self, step: Step) -> str:
        """Pencerenin adım sonundaki gerçek durumu istenenle aynı mı? Aynıysa boş; değilse günlüğe yazılacak not
        (ör. gizleme kapatılamadıysa "gizlemesiz" adımı aslında gizliyle ölçülmüş olur)."""
        if self.window_state is None:
            return ""
        try:
            visible, excluded = self.window_state()
        except Exception:
            log.debug("FPS deneyi: pencerenin durumu okunamadı", exc_info=True)
            return ""
        if bool(visible) != bool(step.window):
            return "PENCERE " + ("AÇILAMADI" if step.window else "KAPANMADI")
        if step.window and excluded is not None and bool(excluded) != bool(step.excluded):
            return "pencere ekran görüntüsünden " + ("GİZLENEMEDİ" if step.excluded else "gizli KALDI")
        return ""

    def _corner_shot(self, index: int, step: Step) -> str:
        """Oyun ekranının dört köşesinin (FPS sayacı birindedir) tek görüntüsü: adımın sonunda, durum değişmeden
        önce. Dosya adını döndürür."""
        if self.folder is None:
            return ""
        try:
            from PIL import Image
            if self._gdi is None:
                self._gdi = self.make_grabber("gdi")
            parts = {name: self._gdi.grab_array(*corner_rect(self.rect, name))
                     for names in MOSAIC_ORDER for name in names}
            self.folder.mkdir(exist_ok=True)
            name = f"deney_{self.stamp}_{index + 1:02d}_{step.key}.png"
            Image.fromarray(mosaic(parts)).save(self.folder / name)
            return name
        except Exception as exc:  # noqa: BLE001 — köşe görüntüsü bir kolaylık; deneyi durdurmamalı
            log.debug("FPS deneyi: köşe görüntüsü alınamadı (%s)", exc)
            return ""

    def _gpu_summary(self, w0: float, w1: float) -> dict:
        """Adımın (geçiş süresi dışındaki) performans ölçümlerinin ortalaması."""
        with self._lock:
            picked = [(v, o, dt) for wall, v, o, dt in self._samples if wall - dt >= w0 + SETTLE_S - 1.0 and
                      wall <= w1 + 0.3]
        if not picked:
            return {}
        total = sum(dt for _v, _o, dt in picked) or 1.0
        out: dict = {}
        for key in ("gpu_kullanim", "oyun_gpu", "program_gpu", "program_islemci"):
            vals = [(v.get(key), dt) for v, _o, dt in picked if v.get(key) is not None]
            if vals:
                out[key] = sum(val * dt for val, dt in vals) / sum(dt for _val, dt in vals)
        others: dict[str, float] = {}
        for _v, o, dt in picked:
            for name, used in (o or {}).items():
                others[name] = others.get(name, 0.0) + used * dt / total
        out["otekiler"] = dict(sorted(others.items(), key=lambda kv: -kv[1])[:4])
        return out

    def _front_hwnd(self) -> int:
        """Öndeki pencere (kullanıcı oyuna döndüyse oyunun penceresi); bilinmiyorsa 0."""
        if self.front_window is None:
            return 0
        try:
            return int(self.front_window() or 0)
        except Exception:  # noqa: BLE001
            return 0

    def _game_in_front(self) -> bool | None:
        """Önde bir oyun (bu program, Windows'un kendi pencereleri ve katmanlar dışında bir program) mı var?
        Öğrenilemezse None."""
        if self.foreground is None:
            return None
        try:
            name = str(self.foreground() or "").lower()
        except Exception:  # noqa: BLE001
            return None
        if not name:
            return None
        return not (name == self.own_name or name in onde.SHELL_EXES or name in onde.OVERLAY_EXES)

    def _wait_for_game(self) -> bool:
        """Geri sayım bitti: oyun önde değilse FRONT_WAIT_S kadar daha beklenir; yine gelmezse deney başlamaz
        (False). Bir deney baştan sona bu programın penceresi öndeyken geçmişti; ölçüler
        oyunu değil masaüstünü gösteriyordu, deney yeniden yapılmak zorunda kaldı."""
        if self._game_in_front() is not False:
            return True
        log.warning("FPS deneyi: geri sayım bitti ama oyun önde değil; %d sn daha bekleniyor", FRONT_WAIT_S)
        t = self.clock()
        end = t + FRONT_WAIT_S
        while t < end:
            self.show(True, f"FPS deneyi oyunu bekliyor · oyuna tıklayın ({int(end - t + 0.999)} sn)", True)
            t += 0.5
            if not self._wait(t):
                return False
            if self._game_in_front() is not False:
                log.info("FPS deneyi: oyun öne geldi, %g sn sonra başlıyor", FRONT_READY_S)
                self.show(True, f"FPS deneyi {int(FRONT_READY_S)} sn sonra başlıyor", True)
                return self._wait(self.clock() + FRONT_READY_S)
        self.no_game = True
        log.warning("FPS deneyi başlamadı: oyun öne gelmedi (önde bu program ya da masaüstü vardı)")
        self.say("FPS deneyi BAŞLAMADI: oyun önde değildi. Ölçüm ancak oyun öndeyken anlamlıdır. Oyunu açın, \"FPS "
                 "deneyi\" düğmesine basın ve geri sayım bitmeden oyuna tıklayın.")
        return False

    def _run_step(self, index: int, step: Step, start: float) -> dict:
        end = start + self.step_s
        w0 = self.wall()
        self.say(f"FPS deneyi {index + 1}/{len(self.steps)}: {step.title}")
        rec: dict = {"i": index + 1, "key": step.key, "title": step.title, "t0": w0}
        changed_priority = False
        if self.foreground is not None:
            # Oyun önde değilse (kullanıcı oyuna dönmediyse) çoğu oyun FPS'ini kendisi düşürür: ölçüm geçersiz olur
            try:
                front = str(self.foreground() or "")
            except Exception:  # noqa: BLE001
                front = ""
            if front != self._front or step.child:   # (WGC adımları öndeki pencereyi yakalar/sayar: hep yazılır)
                self._front = rec["on"] = front
            if front and front.lower() == self.own_name and not self._warned_front:
                # Kullanıcı oyuna dönmemiş: önde bu programın penceresi var. Deney sürer (dönebilir) ama söylenir.
                self._warned_front = True
                log.warning("FPS deneyi: oyun önde değil (önde bu program var): ölçümler geçersiz olabilir")
                self.say("UYARI: oyun önde değil (önde bu programın penceresi var). Ölçüm oyun öndeyken anlamlıdır: "
                         "oyuna tıklayın; deney bitince bir kez daha çalıştırın.")
        try:
            if step.gpu_low is not None:
                changed_priority = True
                rec["oncelik_oldu"] = bool(self.set_gpu_priority(step.gpu_low))
            self.show(bool(step.window), step.label if step.window else "", step.excluded if step.window else None)
            tail = 0.6
            if step.child:
                # Yardımcı süreç yakalar/sayar (end - WGC_TAIL_S'e kadar) ve ölçülerini dosyaya yazar. Sonuç adımın
                # içinde beklenmez (geç yazarsa sonraki adımın süresinden yerdi): deneyin sonunda toplanır (_collect).
                tail = WGC_TAIL_S + 0.5
                child = self._children.get(step.key)
                if child and child.go(self._front_hwnd() if step.child != "ekran" else 0):
                    rec["bekleyen"] = True
                else:
                    rec["yardimci"] = {"hata": (child.error if child else "") or "süreç başlatılamadı"}
            # Köşe görüntüsü adımın sonuna doğru, adımın açtıkları hâlâ açıkken alınır (sayaç son saniyeyi gösterir)
            shots: list[str] = []

            def shoot() -> None:
                shots.append(self._corner_shot(index, step))

            if step.capture:
                # Yardımcı süreç de çalışıyorsa bu süreçteki yakalama o bitene kadar sürer (sayım, canlı çevirinin
                # hâli açıkken yapılsın); köşe görüntüsü yine aynı anda alınır
                cap_end = end - WGC_TAIL_S + 0.15 if step.child else end - tail
                rec["yakalama"] = self._capture(step, cap_end, shot=(end - tail, shoot))
            else:
                self._wait(end - tail)
            if not shots:
                shoot()
            rec["kose"] = shots[0]
            note = self._window_note(step)
            if note:
                rec["pencere"] = note
        except Exception as exc:     # (bir adımın hatası deneyi bitirmesin)
            log.exception("FPS deneyi: adım hata verdi (%s)", step.key)
            rec["hata"] = str(exc)
        finally:
            # Adımın açtıkları adım bitmeden kapanır: bir sonraki adım temiz başlasın
            if step.capture:
                self._release_grabbers()
            if changed_priority:
                try:
                    self.set_gpu_priority(self.low_default)
                except Exception:
                    log.debug("FPS deneyi: ekran kartı önceliği geri konamadı", exc_info=True)
        self._wait(end)
        rec["t1"] = self.wall()
        return rec

    # --- günlük -----------------------------------------------------------------------------------------------
    @staticmethod
    def _clock_text(wall: float) -> str:
        return time.strftime("%H:%M:%S", time.localtime(wall)) + f".{int(wall * 10) % 10}"

    def _capture_text(self, rec: dict, which: str = "yakalama") -> str:
        """Adımın yakalama ölçüleri (yoksa boş). which: "yakalama" (bu süreçteki) | "yardimci" (WGC süreci)."""
        cap = rec.get(which)
        if not cap:
            return ""
        parts: list[str] = []
        if cap.get("kare_sn") is not None:
            # (WGC, "say"): oyunun penceresine saniyede gelen kare; FPS sayacıyla karşılaştırılır
            text = (f"oyunun penceresine gelen kare {cap['kare_sn']:.0f}/sn ({cap.get('kare', 0)} kare, "
                    f"{cap.get('say_sn', 0.0):.1f} sn; en uzun ara {cap.get('en_uzun_ara_ms', 0.0):.0f} ms)")
            if cap.get("pencere_boyut"):
                text += f", pencere {cap['pencere_boyut'][0]}x{cap['pencere_boyut'][1]}"
            if cap.get("sinir") is not None:
                text += ", çerçeve " + ("kapatıldı" if cap["sinir"] else "kapatılamadı")
            parts.append(text)
        if cap.get("bakis"):
            n = cap["bakis"]
            timed = max(1, int(cap.get("olculen") or n))                 # (oturumu açan ilk bakış ayrı yazılır)
            first = cap.get("ilk_ms") or []
            text = (f"{n} bakış, {cap.get('yeni_kare', 0)} yeni kare, yakalama ort. "
                    f"{cap.get('ms', 0.0) / timed:.0f} ms (en uzun {cap.get('en_uzun_ms', 0.0):.0f} ms, işlemci "
                    f"{cap.get('islemci_ms', 0.0) / timed:.0f} ms"
                    + (f", ilk {SETTLE_S:g} sn {sum(first) / len(first):.0f} ms" if first else "")
                    + (f", oturumun açılması {cap['acilis_ms']:.0f} ms" if "acilis_ms" in cap else "") + ")")
            if cap.get("ekran_kare") is not None:
                text += f", ekrana gelen kare {cap['ekran_kare']:.0f}/sn"
            if cap.get("arka_uc"):
                text += f", arka uç {cap['arka_uc']}"
            if cap.get("tutma") is not None and "tut" in rec["key"]:
                text += ", kare tutma " + ("açık" if cap["tutma"] else "KURULAMADI")
            if cap.get("pencere_boyut"):
                text += f", pencere {cap['pencere_boyut'][0]}x{cap['pencere_boyut'][1]}"
            if cap.get("sinir") is not None:
                text += ", çerçeve " + ("kapatıldı" if cap["sinir"] else "kapatılamadı")
            if cap.get("surum"):
                text += f", {cap['surum']}"
            parts.append(text)
        if cap.get("hata"):
            parts.append(f"HATA: {cap['hata']}" + (f" ({cap['hata_sayisi']} kez)" if cap.get("hata_sayisi") else ""))
        return " · ".join(parts)

    def line(self, rec: dict) -> str:
        """Bir adımın günlük satırı (adım biter bitmez yazılır)."""
        parts = [(f"FPS deneyi {rec['i']:02d}/{len(self.steps):02d} [{rec['key']}] "
                  f"{self._clock_text(rec['t0'])}–{self._clock_text(rec.get('t1', rec['t0']))} · {rec['title']}")]
        text = self._capture_text(rec)
        if text:
            parts.append(text)
        if rec.get("bekleyen"):
            parts.append("yardımcı süreç (WGC) çalıştı: ölçüleri sondaki özette")
        elif rec.get("yardimci"):
            parts.append("yardımcı süreç (WGC): " + self._capture_text(rec, "yardimci"))
        if "oncelik_oldu" in rec:
            parts.append("öncelik " + ("değişti" if rec["oncelik_oldu"] else "DEĞİŞTİRİLEMEDİ"))
        if "on" in rec:
            parts.append(f"öndeki program: {rec['on'] or 'bilinmiyor'}")
        if rec.get("pencere"):
            parts.append(rec["pencere"])
        if rec.get("kose"):
            parts.append(f"köşe görüntüsü {rec['kose']}")
        if rec.get("hata"):
            parts.append(f"HATA: {rec['hata']}")
        return " · ".join(parts)

    def summary_line(self, rec: dict) -> str:
        """Deneyin sonunda yazılan özet satırı: adımın ekran kartı payları (performans ölçümleri 2 saniyede bir gelir;
        adım biterken sonuncusu henüz gelmemiştir) ve yardımcı süreçle yapılan adımların yakalama ölçüleri. Yazacak
        bir şey yoksa boş."""
        parts = [f"FPS deneyi özet {rec['i']:02d}/{len(self.steps):02d} [{rec['key']}]"]
        if rec.get("bekleyen"):
            text = self._capture_text(rec, "yardimci")
            if text:
                parts.append("WGC: " + text)
        gpu = rec.get("gpu") or {}
        if gpu:
            def pct(key: str) -> str:
                return "?" if gpu.get(key) is None else f"%{gpu[key]:.0f}"
            text = f"ekran kartı {pct('gpu_kullanim')}, oyun {pct('oyun_gpu')}, program {pct('program_gpu')}"
            if gpu.get("otekiler"):
                text += ", ötekiler: " + ", ".join(f"{name} %{used:.0f}" for name, used in gpu["otekiler"].items())
            parts.append(text)
        return " · ".join(parts) if len(parts) > 1 else ""

    def _collect(self) -> None:
        """Deney bitince: yardımcı süreçlerin sonuçları ve adımların ekran kartı payları; özet satırları günlüğe."""
        for rec in self.results:
            if rec.get("bekleyen"):
                child = self._children.get(rec["key"])
                rec["yardimci"] = child.result(timeout=1.5) if child is not None else {"hata": "süreç yok"}
            rec["gpu"] = self._gpu_summary(rec["t0"], rec.get("t1", rec["t0"]))
            text = self.summary_line(rec)
            if text:
                log.info("%s", text)

    def _clean_old_shots(self) -> None:
        """Önceki deneylerin köşe görüntüleri silinir (klasör büyümesin); yalnızca bu deneyinkiler kalır."""
        if self.folder is None:
            return
        try:
            for old in self.folder.glob("deney_*.png"):
                if not old.name.startswith(f"deney_{self.stamp}_"):
                    old.unlink()
        except OSError:
            pass

    # --- akış -------------------------------------------------------------------------------------------------
    def run(self) -> None:
        cancelled = False
        if self.thread_setup is not None:
            try:
                self.thread_setup()
            except Exception:
                log.debug("FPS deneyi: iş parçacığı önceliği ayarlanamadı", exc_info=True)
        try:
            cancelled = not self._run()
        except Exception:
            log.exception("FPS deneyi yarıda kaldı")
            cancelled = True
        finally:
            self._cleanup()
            try:
                if self.on_done is not None:
                    self.on_done(self.results, cancelled)
            except Exception:
                log.exception("FPS deneyi: bitiş bildirimi hata verdi")

    def _run(self) -> bool:
        w, h = self.rect[2:]
        log.info("FPS deneyi (%d. düzen) başlıyor: %d adım × %g sn (geri sayım %d sn), oyun ekranı %dx%d, ekran "
                 "kartı önceliği ayarı: %s, köşe: %s", PLAN_NO, len(self.steps), self.step_s, self.countdown_s, w, h,
                 "normalin altı" if self.low_default else "normal", self.corner)
        self._clean_old_shots()
        if self.perf is not None:
            try:
                self.perf.add_listener(self._on_sample)
            except Exception:
                log.debug("FPS deneyi: performans ölçümüne bağlanılamadı", exc_info=True)
        # WGC süreçleri şimdiden açılır (kitaplıkların yüklenmesi adımın süresinden yemesin)
        for step in self.steps:
            if step.child and self.app_dir is not None:
                child = self.wgc_factory(self.app_dir, step.rate, max(1.0, self.step_s - WGC_TAIL_S), step.wgc_min_ms,
                                         folder=self.folder or self.app_dir, key=step.key, mode=step.child)
                child.start()
                self._children[step.key] = child
        t = self.clock()
        for left in range(self.countdown_s, 0, -1):
            self.show(True, f"FPS deneyi {left} sn sonra başlıyor · oyuna dönün", True)
            t += 1.0
            if not self._wait(t):
                return False
        if not self._wait_for_game():
            self.show(False, "", None)
            return False
        self.show(False, "", None)
        t0 = self.clock()
        log.info("FPS deneyi: geri sayım bitti, 1. adım başladı (videoda yazının kaybolduğu an)")
        for index, step in enumerate(self.steps):
            if self.cancel.is_set():
                return False
            rec = self._run_step(index, step, t0 + index * self.step_s)
            self.results.append(rec)
            log.info("%s", self.line(rec))
        if self.cancel.is_set():
            return False
        self.show(True, "FPS deneyi bitti", True)
        done = self.clock() + END_S
        # Son performans ölçümü (2 saniyede bir) gelsin, sonra özet: "bitti" yazısı ekrandayken
        self._wait(self.clock() + min(2.2, END_S))
        if self.cancel.is_set():
            return False
        self._collect()
        log.info("FPS deneyi bitti: %d adım", len(self.results))
        self._wait(done)
        return not self.cancel.is_set()

    def _cleanup(self) -> None:
        for action in (lambda: self.show(None, "", None), self._release_grabbers,
                       lambda: self.set_gpu_priority(self.low_default)):
            try:
                action()
            except Exception:
                log.debug("FPS deneyi: toparlama adımı hata verdi", exc_info=True)
        if self._gdi is not None:
            self._close(self._gdi)
            self._gdi = None
        for child in self._children.values():
            child.kill()
        self._children.clear()
        if self.perf is not None:
            try:
                self.perf.remove_listener(self._on_sample)
            except Exception:
                log.debug("FPS deneyi: performans ölçümünden ayrılamadı", exc_info=True)
