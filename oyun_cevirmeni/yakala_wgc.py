"""Canlı çevirinin ekran yakalaması, WGC (Windows Graphics Capture) ile: yardımcı süreç ve ona bağlanan uç.

Neden: FPS deneyi (bkz. deney.py). Canlı çeviri açıkken oyunun FPS sayacı 111'den 59'a
iniyordu; düşüş yalnızca çeviri penceresi DXGI masaüstü çoğaltmayla (dxcam'ın olağan yolu) birlikteyken oluyor:

    hiçbir şey açık değil 111-113 · pencere + DXGI 59 · pencere + GDI 103 · pencere + WGC 103-104

(O sırada oyunun penceresine saniyede yine ~99 kare geliyordu: gerçek kayıp ~%10, sayaç o durumda yanlış ölçüyor.
Yine de sayacın yarıya inmesi rahatsız edici.) GDI ile bakış başına 53 ms, WGC ile 16 ms ölçüldü: canlı çeviri
WGC'ye geçer.

Neden ayrı süreç: WGC için dxcam'ın "winrt" arka ucu ve winrt-Windows.Graphics.Capture paketleri gerekir. Program
Windows OCR için winrt paketlerinin başka bir sürümünü kullanıyor; aynı ortama kurmak OCR'ı bozardı. Paketler program
klasöründeki "wgc_paketleri" klasöründedir (kur.bat kurar); yalnızca bu süreç onları yükler. Süreç çökerse yalnızca
yakalama gider: program kendiliğinden eski yola (DXGI) döner (bkz. screen_ocr.ScreenGrabber).

Nasıl: program (WgcCapture) ekran boyutunda bir paylaşılan bellek açar ve süreci başlatır:

    pythonw -m oyun_cevirmeni.yakala_wgc <bağlantı adresi> <bellek adı> <en> <boy>

Süreç programa bağlanır (multiprocessing.connection: Windows'ta adlandırılmış kanal; konsolsuz pythonw'da standart
giriş/çıkışa güvenilmez), WGC oturumunu açar ve "merhaba" der. Sonra her istekte ekranın o anki karesini paylaşılan
belleğe kopyalar; program oradan istediği bölgeyi kendi belleğine alır. İstek/yanıt sırayla gider: süreç yalnızca
istek gelince yazar, program yalnızca yanıt gelince okur.

Karenin tazeliği: WGC'nin kare havuzu dolunca (2 kare) yeni kare üretilmez; program saniyede 3-10 kez baktığı için
havuzdaki kare bir önceki bakışın hemen ardından kalmış ESKİ karedir (yeni beliren altyazı bir bakış geç görülürdü).
Bu yüzden her bakışta iki kare alınır: ilki havuzu boşaltır (son değişikliği verir), ikincisi bir sonraki kareyi
kısa süre (FRAME_WAIT_MS) bekler; gelirse o kullanılır. Ekran hiç değişmediyse kare gelmez ("yeni kare yok").

Tek kopya: önceden iki kare de belleğe kopyalanıyordu (4K'da ikisi de 33 MB; günlükte "kare başına 2.0
kopya"). Artık iki kare de ekran kartında okuma yüzeyine alınır, belleğe yalnızca sonuncusu BİR kez kopyalanır
(Camera._latest; dxcam'ın iç yöntemleriyle. Olmazsa süreç eski iki kopyalı yola döner ve nedenini bildirir).
Bakış başına sürenin uzamaması için iki önlem daha: süreç kendi önceliğini "normal"e
alır ve Windows'un arka plan kısıtlamasından çıkar (_full_speed; program "normalin altı" çalışır, bu süreç onu
devralıyordu), ve her bakışın süresi parçalarıyla ölçülür (kare alma, bekleme, ekran kartından alma, belleğe kopya;
işlemci süresi, sayfa hatası, çalıştığı çekirdek): yavaşlarsa nedeni günlükten görülsün."""
from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets
import subprocess
import sys
import threading
import time
from multiprocessing import connection, shared_memory
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

ENV_KEY = "OYUN_CEVIRMENI_WGC_ANAHTAR"   # bağlantı anahtarı sürece ortam değişkeniyle verilir (komut satırında görünmez)
PACKAGES_DIR = "wgc_paketleri"
WIN11_BUILD = 22000       # sarı yakalama çerçevesi ancak Windows 11'de kapatılabiliyor (IsBorderRequired)
FRAME_WAIT_MS = 18        # bir sonraki kare en çok bu kadar beklenir (60 FPS'lik oyunda bir kare 16,7 ms)
HELLO_TIMEOUT_S = 30.0    # süreç bu kadar sürede "merhaba" demezse vazgeçilir (ilk açılışta kitaplıklar yüklenir)
GRAB_TIMEOUT_S = 2.0      # bir bakışın yanıtı en çok bu kadar beklenir
OPEN_TIMEOUT_S = 6.0      # ... oturum yeniden açılacaksa (bekletildikten sonraki ilk bakış)
IDLE_EXIT_S = 6 * 3600.0  # süreç bu kadar istek almazsa kendiliğinden kapanır (program kapanınca bağlantı kopar ve
#                           süreç hemen kapanır; bu yalnızca beklenmeyen durumlar için)
FIRST_TRIES = 12          # oturum yeni açıldı, ilk kare henüz gelmedi: bu kadar kez (her biri FRAME_WAIT_MS) beklenir
CREATE_NO_WINDOW = 0x08000000
ENV_SPEED = "OYUN_CEVIRMENI_WGC_HIZ"     # "0": süreç önceliğine ve kısıtlamaya dokunmaz (ayar screen.wgc_full_speed)
PARTS = ("al", "bekle", "sahne", "harita", "kopya")   # bir bakışın parçaları (Camera._latest): kare alma, yeni kareyi
#           bekleme, ekran kartında kopya komutu, ekran kartının bitirmesini bekleme (Map), belleğe kopya
# tek kopyalı yolun kullandığı dxcam 0.3.0 iç yöntemleri (biri yoksa eski yol)
SINGLE_NEEDS = ("_acquire_new_frame", "_multithread_guard", "_copy_region_to_stage", "_release_frame_if_late_release",
                "_stagesurf", "_processor", "_duplicator", "rotation_angle")


class WgcError(RuntimeError):
    """WGC ile yakalanamadı (süreç yanıt vermedi, kapandı, ekran boyutu değişti…): çağıran eski yola döner."""


class SizeChanged(Exception):
    """Ekranın boyutu paylaşılan belleğinkiyle aynı değil (çözünürlük değişti)."""


def supported() -> bool:
    """WGC kendiliğinden seçilsin mi: yalnızca Windows 11'de (Windows 10'da ekranın çevresine sarı çerçeve çizilir)."""
    if os.name != "nt":
        return False
    try:
        return int(sys.getwindowsversion().build) >= WIN11_BUILD
    except (AttributeError, ValueError):
        return False


def app_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def installed(folder=None) -> bool:
    """WGC paketleri (kur.bat kurar: winrt 3.2.1; dxcam programın kendi ortamındadır) yerinde mi?"""
    base = Path(folder) if folder else app_dir()
    return (base / PACKAGES_DIR / "winrt" / "windows" / "graphics" / "capture").is_dir()


# --- yardımcı süreç --------------------------------------------------------------------------------------------------

class Camera:
    """Sürecin içinde: dxcam'ın WGC oturumu. Ana ekranın karesini paylaşılan belleğe (dst) kopyalar."""

    def __init__(self, dxcam_module, dst: np.ndarray, clock=time.perf_counter):
        self.dxcam, self.dst, self.clock = dxcam_module, dst, clock
        self.cam = None
        self.have = False                 # dst'de BU oturumdan alınmış bir kare var mı
        self.direct = True                # kare doğrudan paylaşılan belleğe kopyalanır (dxcam'ın iç yolu)
        self.direct_error = ""            # ... o yol hata verdiyse nedeni (o zaman grab() kullanılır)
        self.open_ms = 0.0
        self.fresh_open = False           # oturum az önce açıldı (yanıta bilgisi eklenir)
        self.direct_told = False          # iç yolun hatası programa bildirildi mi
        self.single = False               # tek kopyalı yol kullanılıyor (bkz. _latest); open() karar verir
        self.single_error = ""            # ... kullanılamıyorsa nedeni (bu süreçte bir daha denenmez)
        self.single_told = False
        self.parts = [0.0] * len(PARTS)   # son bakışın parçaları, saniye (yalnızca tek kopyalı yolda)
        self.lost = 0                     # "yeni kare geldi" denildi ama havuzda yoktu (geç kalmış bildirim; zararsız)

    def open(self) -> None:
        if self.cam is not None:
            return
        started = self.clock()
        cam = self.dxcam.create(backend="winrt", output_color="BGRA")
        if cam is None:
            raise RuntimeError("dxcam (winrt) başlatılamadı")
        h, w = self.dst.shape[:2]
        if (int(cam.width), int(cam.height)) != (w, h):
            with contextlib.suppress(Exception):
                cam.release()
            raise SizeChanged(f"ekran {cam.width}x{cam.height}, beklenen {w}x{h}")
        self.cam, self.have, self.fresh_open = cam, False, True
        self.open_ms = (self.clock() - started) * 1000.0
        if not self.single_error:
            dup = getattr(cam, "_duplicator", None)
            missing = [n for n in SINGLE_NEEDS if not hasattr(cam, n)]
            if not missing and not callable(getattr(dup, "_wait_for_frame_arrival", None)):
                missing = ["_duplicator._wait_for_frame_arrival"]
            self.single = not missing
            if missing:
                self.single_error = "dxcam'da yok: " + ", ".join(missing)

    def close(self) -> None:
        cam, self.cam, self.have = self.cam, None, False
        if cam is not None:
            with contextlib.suppress(Exception):
                cam.release()

    def _into(self) -> bool:
        """Yeni bir kare geldiyse dst'ye kopyalar (gelmediyse FRAME_WAIT_MS kadar bekleyip False döner)."""
        cam = self.cam
        h, w = self.dst.shape[:2]
        into = getattr(cam, "_grab_into", None) if self.direct else None
        if callable(into):
            # dxcam'ın kendi sürekli yakalama döngüsünün kullandığı yol: kare, ekran kartından doğrudan verilen
            # belleğe kopyalanır (grab() önce kendi dizisine kopyalar: 4K'da fazladan 33 MB'lık bir kopya). dxcam'ın
            # iç yöntemi: başka sürümde olmayabilir. Hata verirse bu süreçte bir daha
            # denenmez; deneyde çalışan grab() ile sürer (bakış başına birkaç ms daha yavaş).
            try:
                ok, _ticks, fw, fh = into((0, 0, w, h), self.dst)
            except Exception as exc:  # noqa: BLE001 — iç yol çalışmıyor: açık yola düşülür
                self.direct, self.direct_error = False, f"{type(exc).__name__}: {exc}"
            else:
                if not ok and (fw or fh):
                    raise SizeChanged(f"kare {fw}x{fh}, beklenen {w}x{h}")
                return bool(ok)
        frame = cam.grab()
        if frame is None:
            return False
        if tuple(frame.shape) != tuple(self.dst.shape):
            raise SizeChanged(f"kare {frame.shape[1]}x{frame.shape[0]}, beklenen {w}x{h}")
        np.copyto(self.dst, frame)
        return True

    def _latest(self) -> int:
        """Tek kopyalı yol: bakışın iki karesi de ekran kartında okuma yüzeyine alınır (komut sıraya girer,
        işlemciyi tutmaz), belleğe (dst) yalnızca SONUNCUSU, bir kez kopyalanır. Döner: 1 (kopyalandı) ya da 0 (yeni
        kare yok).

        Sıra: havuzdaki son kare alınır ve hemen yüzeye kopyalanır (ekrandaki son değişiklik odur; ekran sonra hiç
        değişmezse bir daha gelmez, kaybolmamalı); FRAME_WAIT_MS içinde yenisi gelirse o da alınıp yüzeye kopyalanır
        (öncekinin üstüne); sonra yüzey bir kez açılıp dst'ye kopyalanır. Önceden her iki kare için ayrı ayrı
        yüzey açılıp 33 MB kopyalanıyordu.

        dxcam 0.3.0'ın _grab_into'sunun kullandığı iç yöntemlerle, aynı sırayla. "Kare geldi" denip de havuzda kare
        çıkmazsa (geç kalmış bir bildirim) yüzeydeki önceki kare kullanılır; sayılır (lost)."""
        cam = self.cam
        dup = cam._duplicator
        h, w = self.dst.shape[:2]
        if (int(cam.width), int(cam.height)) != (w, h):
            raise SizeChanged(f"ekran {cam.width}x{cam.height}, beklenen {w}x{h}")
        p, clock = self.parts, self.clock
        region = (0, 0, w, h)
        staged = 0
        t = clock()

        def lap(i: int) -> None:
            nonlocal t
            now = clock()
            p[i] += now - t
            t = now

        def stage() -> None:
            """Eldeki kare ekran kartında okuma yüzeyine kopyalanır (kare bırakılır)."""
            nonlocal staged
            with cam._multithread_guard():
                fw, fh = cam._copy_region_to_stage(region)
            if (int(fw), int(fh)) != (w, h):
                raise SizeChanged(f"kare {fw}x{fh}, beklenen {w}x{h}")
            staged += 1
            lap(2)

        try:
            held = cam._acquire_new_frame(wait_for_frame=False)       # havuzda bekleyen son kare
            lap(0)
            if held:
                stage()
                arrived = dup._wait_for_frame_arrival()               # yenisi kısa sürede gelirse o
                lap(1)
                if arrived:
                    if cam._acquire_new_frame(wait_for_frame=False):
                        lap(0)
                        stage()
                    else:
                        self.lost += 1                                # geç kalmış bildirim: yüzeydeki kare geçerli
                        lap(0)
            else:
                held = cam._acquire_new_frame(wait_for_frame=True)    # havuz boştu: bir sonraki kare kısa süre beklenir
                lap(1)
                if held:
                    stage()
            if not staged:
                return 0
            with cam._multithread_guard():
                rect = cam._stagesurf.map()                           # ekran kartı kopyayı bitirene dek bekler
                lap(3)
                try:
                    cam._processor.process_into(rect, w, h, region, cam.rotation_angle, self.dst)
                finally:
                    cam._stagesurf.unmap()
                lap(4)
        finally:
            cam._release_frame_if_late_release()
        return 1

    def _take(self) -> int:
        """Bir bakışın karesi dst'ye; döner: kopya sayısı (0: yeni kare yok)."""
        if self.single:
            try:
                return self._latest()
            except SizeChanged:
                raise
            except Exception as exc:  # noqa: BLE001 — iç yöntemler beklendiği gibi değil: eski yola dönülür
                # (elde kare kaldıysa eski yolun ilk çağrısı onu bırakır: update_frame eldekini bırakarak başlar)
                self.single, self.single_error = False, f"{type(exc).__name__}: {exc}"
        if self._into():
            return 1 + int(self._into())      # havuzdaki kare eskiydi; bir sonraki geldiyse o (bkz. modül açıklaması)
        return 0

    def grab(self, fresh: bool) -> tuple[bool, bool, int]:
        """Ekranın o anki karesini dst'ye alır. Döner: (dst'de geçerli kare var mı, eski kare mi, kopya sayısı).

        fresh: son bakıştan beri ekran değişmediyse kare yok sayılır (canlı çeviri boşuna okumasın). Değilse ekran
        değişmemişse dst'deki son kare geçerlidir (ekranda duran görüntü odur)."""
        self.open()
        self.parts = [0.0] * len(PARTS)
        copies = self._take()
        if copies:
            self.have = True
            return True, False, copies
        if fresh:
            return False, False, 0
        if self.have:
            return True, True, 0
        for _ in range(FIRST_TRIES):          # oturum yeni açıldı: ilk kare bekleniyor
            copies = self._take() if self.single else int(self._into())
            if copies:
                self.have = True
                return True, False, copies
        return False, False, 0

    def info(self) -> dict:
        out: dict = {"acilis_ms": round(self.open_ms, 1)}
        if self.direct_error:
            out["dolayli"] = self.direct_error            # kare iki kopyayla alınıyor (iç yol hata verdi)
        out["tek"] = "" if self.single else (self.single_error or "kapalı")   # "": tek kopyalı yol kullanılıyor
        with contextlib.suppress(Exception):
            out["cerceve"] = bool(self.cam._duplicator._session.is_border_required)   # True: sarı çerçeve çiziliyor
        with contextlib.suppress(Exception):
            from importlib.metadata import version
            out["surum"] = f"dxcam {version('dxcam')}, winrt-runtime {version('winrt-runtime')}"
        return out


def _full_speed() -> str:
    """Bu süreç tam hızda çalışsın: öncelik sınıfı "normal" (programın "normalin altı" önceliğini devralır)
    ve Windows'un arka plan kısıtlaması (güç kısıtlaması / verimlilik kipi) kapalı. Süreç penceresizdir; işi bakış
    başına iki kısa bellek kopyasıdır ve ne kadar çabuk biterse program yeni yazıyı o kadar çabuk görür. Oyunun
    işlemci payından aldığı, bir çekirdeğin onda biri kadardır. Döner: günlük için kısa durum ("" : Windows değil).
    Hata verirse süreç olduğu gibi sürer."""
    if sys.platform != "win32":
        return ""
    notes = []
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        handle = k32.GetCurrentProcess()
        k32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.SetPriorityClass.restype = wintypes.BOOL
        notes.append("öncelik normal" if k32.SetPriorityClass(handle, 0x00000020) else "öncelik değiştirilemedi")

        class Throttling(ctypes.Structure):           # PROCESS_POWER_THROTTLING_STATE
            _fields_ = [("Version", wintypes.ULONG), ("ControlMask", wintypes.ULONG), ("StateMask", wintypes.ULONG)]

        state = Throttling(1, 0x1, 0)                 # EXECUTION_SPEED denetlensin, kısıtlama KAPALI
        k32.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.SetProcessInformation.restype = wintypes.BOOL
        ok = k32.SetProcessInformation(handle, 4, ctypes.byref(state), ctypes.sizeof(state))   # ProcessPowerThrottling
        notes.append("kısıtlama kapalı" if ok else "kısıtlama ayarlanamadı")
    except Exception as exc:  # noqa: BLE001 — önlem; yakalamayı etkilememeli
        notes.append(f"hız ayarı yapılamadı ({type(exc).__name__})")
    return ", ".join(notes)


def _probe():
    """Bakış başına ölçüm için işlev döndürür: () -> (sürecin sayfa hatası sayacı, üstünde çalışılan mantıksal
    işlemcinin numarası). Windows dışında ya da kurulamazsa None."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class Counters(ctypes.Structure):             # PROCESS_MEMORY_COUNTERS
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]

        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        k32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
        k32.GetCurrentProcessorNumber.restype = wintypes.DWORD
        handle = k32.GetCurrentProcess()

        def read() -> tuple[int, int]:
            c = Counters()
            c.cb = ctypes.sizeof(Counters)
            faults = int(c.PageFaultCount) if k32.K32GetProcessMemoryInfo(handle, ctypes.byref(c), c.cb) else -1
            return faults, int(k32.GetCurrentProcessorNumber())

        read()
        return read
    except Exception:  # noqa: BLE001 — ölçüm; yakalamayı etkilememeli
        return None


def _send(conn, data: dict) -> None:
    conn.send_bytes(json.dumps(data, ensure_ascii=False).encode("utf-8"))


def serve(conn, camera: Camera, clock=time.perf_counter, idle_exit: float = IDLE_EXIT_S, probe=None,
          cpu_clock=time.process_time) -> str:
    """Programın isteklerini yanıtlar; neden bittiğini döndürür ("istek", "bağlantı kapandı", "boşta").
    probe: bkz. _probe (yanıta sayfa hatası ve çekirdek numarası eklenir)."""
    while True:
        try:
            if not conn.poll(idle_exit):
                return "boşta"
            msg = json.loads(conn.recv_bytes())
        except (EOFError, OSError, ValueError):
            return "bağlantı kapandı"             # program kapandı (ya da çöktü): süreç de kapanır
        op = msg.get("op") if isinstance(msg, dict) else None
        if op == "quit":
            return "istek"
        if op == "idle":
            camera.close()                        # oturum kapanır (ekran yakalanmaz), süreç bekler
            out = {"ok": 1}
        elif op == "grab":
            before = None
            if probe is not None:
                try:
                    before = probe()
                except Exception:  # noqa: BLE001
                    probe = None
            cpu0 = cpu_clock()
            started = clock()
            try:
                frame, stale, copies = camera.grab(bool(msg.get("fresh")))
                out = {"ok": 1, "frame": int(frame), "stale": int(stale), "kopya": int(copies),
                       "ms": round((clock() - started) * 1000.0, 2),
                       "cpu": round((cpu_clock() - cpu0) * 1000.0, 2)}
                if camera.single:
                    out["p"] = [round(v * 1000.0, 2) for v in camera.parts]
                if camera.lost:
                    out["kayip"] = int(camera.lost)
                if before is not None:
                    try:
                        after = probe()
                        out["pf"] = max(0, after[0] - before[0]) if min(after[0], before[0]) >= 0 else 0
                        out["cek"] = int(after[1])
                    except Exception:  # noqa: BLE001
                        probe = None
                tell = (camera.direct_error and not camera.direct_told) or (camera.single_error and not camera.single_told)
                if camera.fresh_open or tell:
                    camera.fresh_open, camera.direct_told = False, bool(camera.direct_error)
                    camera.single_told = bool(camera.single_error)
                    out.update(camera.info())
            except SizeChanged as exc:
                camera.close()
                out = {"ok": 0, "err": f"ekran boyutu değişti ({exc})"}
            except Exception as exc:  # noqa: BLE001 — her hata programa bildirilir; o eski yola döner
                camera.close()
                out = {"ok": 0, "err": f"{type(exc).__name__}: {exc}"}
        else:
            out = {"ok": 0, "err": "bilinmeyen istek"}
        try:
            _send(conn, out)
        except (OSError, ValueError):
            return "bağlantı kapandı"


def _attach(name: str):
    """Programın açtığı paylaşılan belleğe bağlanır. (Windows dışında Python bağlanan süreci de belleğin sahibi sayıp
    çıkışta siler: testlerde programın belleği elinden gitmesin.)"""
    try:
        return shared_memory.SharedMemory(name=name, track=False)       # Python 3.13+
    except TypeError:
        shm = shared_memory.SharedMemory(name=name)
        if os.name != "nt":
            with contextlib.suppress(Exception):
                from multiprocessing import resource_tracker
                resource_tracker.unregister(shm._name, "shared_memory")
        return shm


def _load_dxcam():
    """dxcam'ı ve WGC paketlerini yalnızca bu süreç için, ayrı klasörden yükler (bkz. deney_wgc.isolate_winrt)."""
    from .deney_wgc import isolate_winrt
    if not isolate_winrt(app_dir() / PACKAGES_DIR):
        raise RuntimeError("WGC paketleri kurulu değil (kur.bat kurar: wgc_paketleri klasörü)")
    os.environ["DXCAM_WINRT_BORDER_REQUIRED"] = "0"   # yakalanan ekranın çevresine sarı çerçeve çizilmesin
    os.environ["DXCAM_WINRT_CURSOR_CAPTURE"] = "0"    # fare imleci kareye girmesin (yazının üstünde okumayı bozar)
    os.environ["DXCAM_WINRT_FRAME_WAIT_MS"] = str(FRAME_WAIT_MS)
    for name in ("DXCAM_WINRT_MIN_UPDATE_INTERVAL_MS", "DXCAM_WINRT_FRAME_POOL_SIZE"):
        os.environ.pop(name, None)
    if "comtypes" not in sys.modules:
        sys.coinit_flags = 0                          # COM çok iş parçacıklı kipte (ana programdaki gibi)
    import dxcam
    return dxcam


def main(argv: list[str] | None = None, load=_load_dxcam) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 4:
        return 2
    address, shm_name = args[0], args[1]
    try:
        width, height = int(args[2]), int(args[3])
        key = bytes.fromhex(os.environ.pop(ENV_KEY, ""))
        conn = connection.Client(address, authkey=key or None)
    except Exception:  # noqa: BLE001 — bağlanamayan sürecin haber verecek yeri yok; program süre dolunca vazgeçer
        return 3
    shm = dst = camera = None
    try:
        try:
            shm = _attach(shm_name)
            dst = np.ndarray((height, width, 4), dtype=np.uint8, buffer=shm.buf)
            camera = Camera(load(), dst)
            camera.open()                             # hata varsa "merhaba" ile bildirilsin
            speed = "" if os.environ.get(ENV_SPEED, "1") == "0" else _full_speed()
            _send(conn, {"hello": 1, "pid": os.getpid(), "hiz": speed})
        except BaseException as exc:  # noqa: BLE001 — her hata programa bildirilir
            with contextlib.suppress(Exception):
                _send(conn, {"hello": 0, "err": f"{type(exc).__name__}: {exc}"})
            return 1
        serve(conn, camera, probe=_probe())
        return 0
    finally:
        if camera is not None:
            camera.close()
            camera.dst = None
        del dst                                       # (bellek, üstündeki dizi bırakılmadan kapatılamaz)
        if shm is not None:
            with contextlib.suppress(Exception):
                shm.close()
        with contextlib.suppress(Exception):
            conn.close()


# --- programdaki uç --------------------------------------------------------------------------------------------------

class WgcCapture:
    """Programın içinde: yardımcı süreci açar, kareleri ondan alır. Bütün çağrılar aynı iş parçacığından gelmeli
    (ekran işçisi). Durum: "yok" → start() → "starting" → poll() → "ready" ya da "failed" (error: neden)."""

    def __init__(self, size: tuple[int, int], folder=None, popen=subprocess.Popen, clock=time.perf_counter,
                 module: str = "oyun_cevirmeni.yakala_wgc", full_speed: bool = True):
        # Saatler time.perf_counter: Python 3.12 ve öncesinde time.monotonic Windows'ta 15,6 ms'lik
        # adımlarla ilerler; 16 ms süren bir bakış 0, 15 ya da 31 ms görünüyordu.
        self.width, self.height = int(size[0]), int(size[1])
        self.folder = Path(folder) if folder else app_dir()
        self._popen, self.clock, self.module = popen, clock, module
        self.state = "yok"
        self.error = ""
        self.info: dict = {}              # sürecin bildirdikleri: açılış süresi, çerçeve, sürümler
        self.proc = None
        self.conn = None
        self._listener = None
        self._key = b""
        self._shm = None
        self._arr = None
        self._thread = None
        self._result = None               # bağlantıyı bekleyen iş parçacığının sonucu
        self._accepting = False           # o iş parçacığı şu an sürecin bağlanmasını bekliyor (accept içinde)
        self._deadline = 0.0
        self._cold = True                 # bir sonraki bakışta oturum açılacak (yanıt daha uzun beklenir)
        self.started_at = 0.0
        self.ready_ms = 0.0
        self.grabs = self.frames = self.stale = self.copies = 0
        self.total_ms = self.child_ms = 0.0
        # sürecin bildirdiği ölçümler: işlemci süresi, parçalar (PARTS), sayfa hatası, çalıştığı çekirdekler
        self.full_speed = bool(full_speed)
        self.cpu_ms = 0.0
        self.part_ms = [0.0] * len(PARTS)
        self.part_grabs = 0               # parçaları bildirilen bakış sayısı (tek kopyalı yol)
        self.faults = 0
        self.lost = 0
        self.cores: dict[int, int] = {}

    # --- açılış
    def start(self) -> None:
        """Süreci başlatır ve hemen döner (hazır olması 1-3 sn sürer: bkz. poll)."""
        if self.state != "yok":
            return
        self._key = secrets.token_bytes(16)
        self._listener = connection.Listener(authkey=self._key)
        self._shm = shared_memory.SharedMemory(create=True, size=self.width * self.height * 4)
        self._arr = np.ndarray((self.height, self.width, 4), dtype=np.uint8, buffer=self._shm.buf)
        env = dict(os.environ)
        env[ENV_KEY] = self._key.hex()
        env[ENV_SPEED] = "1" if self.full_speed else "0"
        args = [sys.executable, "-m", self.module, str(self._listener.address), self._shm.name,
                str(self.width), str(self.height)]
        self.started_at = self.clock()
        self._deadline = self.started_at + HELLO_TIMEOUT_S
        self.state = "starting"
        try:
            self.proc = self._popen(args, cwd=str(self.folder), env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0)
        except Exception as exc:  # noqa: BLE001 — süreç açılamadı: çağıran eski yola döner
            self._fail(f"yardımcı süreç başlatılamadı: {exc}")
            return
        self._thread = threading.Thread(target=self._accept, name="wgc-baglanti", daemon=True)
        self._thread.start()

    def _accept(self) -> None:
        """(kendi iş parçacığında) Sürecin bağlanmasını ve "merhaba" demesini bekler."""
        listener = self._listener
        self._accepting = True
        try:
            conn = listener.accept()
        except Exception as exc:  # noqa: BLE001
            self._result = ("err", f"bağlantı kurulamadı: {exc}")
            return
        finally:
            self._accepting = False
        try:
            if not conn.poll(HELLO_TIMEOUT_S):
                raise TimeoutError("süreç bağlandı ama hazır olduğunu bildirmedi")
            hello = json.loads(conn.recv_bytes())
            if not isinstance(hello, dict):
                raise TypeError("beklenmeyen yanıt")
        except Exception as exc:  # noqa: BLE001
            with contextlib.suppress(Exception):
                conn.close()
            self._result = ("err", f"yardımcı süreç hazır olamadı: {exc}")
            return
        self._result = ("ok", conn, hello)

    def poll(self) -> str:
        """Durumu ilerletir ve döndürür (beklemez)."""
        if self.state != "starting":
            return self.state
        res = self._result
        if res is None:
            code = self.proc.poll() if self.proc is not None else -1
            if code is not None:
                self._fail(f"yardımcı süreç açılırken kapandı (çıkış kodu {code})")
            elif self.clock() > self._deadline:
                self._fail("yardımcı süreç zamanında hazır olmadı")
            return self.state
        if res[0] != "ok":
            self._fail(res[1])
            return self.state
        _ok, conn, hello = res
        if not hello.get("hello"):
            with contextlib.suppress(Exception):
                conn.close()
            self._fail(str(hello.get("err") or "yardımcı süreç oturumu açamadı"))
            return self.state
        self.conn = conn
        self.info.update({k: v for k, v in hello.items() if k != "hello"})
        self.ready_ms = (self.clock() - self.started_at) * 1000.0
        self._cold = True
        self.state = "ready"
        return self.state

    def _fail(self, reason: str) -> None:
        self.error = reason
        self.stop()
        self.state = "failed"

    # --- kullanım
    def _ask(self, msg: dict, timeout: float) -> dict:
        conn = self.conn
        if conn is None:
            raise WgcError("yardımcı süreç hazır değil")
        try:
            _send(conn, msg)
            if not conn.poll(timeout):
                raise WgcError(f"yardımcı süreç {timeout:g} sn içinde yanıt vermedi")
            reply = json.loads(conn.recv_bytes())
        except WgcError:
            raise
        except (EOFError, OSError, ValueError) as exc:
            code = self.proc.poll() if self.proc is not None else None
            raise WgcError("yardımcı süreç kapandı" + (f" (çıkış kodu {code})" if code is not None else f" ({exc})")) \
                from exc
        if not isinstance(reply, dict):
            raise WgcError("yardımcı süreçten beklenmeyen yanıt")
        return reply

    def grab(self, x: int, y: int, w: int, h: int, fresh_only: bool = False):
        """Ana ekranın (x, y, w, h) bölgesi, (h, w, 4) BGRA dizisi olarak (kendi kopyamız). fresh_only: son bakıştan
        beri ekran değişmediyse None. Olmazsa WgcError: bu nesne bir daha kullanılmaz (çağıran stop() der)."""
        if self.state != "ready":
            raise WgcError("yardımcı süreç hazır değil")
        x, y, w, h = int(x), int(y), int(w), int(h)
        if x < 0 or y < 0 or w <= 0 or h <= 0 or x + w > self.width or y + h > self.height:
            raise WgcError(f"bölge ekranın dışında ({x},{y} {w}x{h}; ekran {self.width}x{self.height})")
        started = self.clock()
        reply = self._ask({"op": "grab", "fresh": bool(fresh_only)}, OPEN_TIMEOUT_S if self._cold else GRAB_TIMEOUT_S)
        if not reply.get("ok"):
            raise WgcError(str(reply.get("err") or "bilinmeyen hata"))
        self._cold = False
        for key in ("acilis_ms", "cerceve", "surum", "dolayli", "tek"):
            if key in reply:
                self.info[key] = reply[key]
        self.grabs += 1
        self.child_ms += float(reply.get("ms") or 0.0)
        self.copies += int(reply.get("kopya") or 0)
        try:                                           # ölçümler; eksik ya da bozuksa sayılmaz
            self.cpu_ms += float(reply.get("cpu") or 0.0)
            parts = reply.get("p")
            if isinstance(parts, list) and len(parts) == len(PARTS):
                for i, v in enumerate(parts):
                    self.part_ms[i] += float(v)
                self.part_grabs += 1
            self.faults += int(reply.get("pf") or 0)
            self.lost = max(self.lost, int(reply.get("kayip") or 0))
            if "cek" in reply:
                core = int(reply["cek"])
                self.cores[core] = self.cores.get(core, 0) + 1
        except (TypeError, ValueError):
            pass
        out = None
        if reply.get("frame"):
            self.frames += 1
            self.stale += int(bool(reply.get("stale")))
            out = self._arr[y:y + h, x:x + w].copy()
        self.total_ms += (self.clock() - started) * 1000.0
        return out

    def alive(self) -> bool:
        """Süreç duruyor mu (açılıyor ya da hazır)?"""
        return self.state in ("starting", "ready") and self.proc is not None and self.proc.poll() is None

    def idle(self) -> None:
        """Oturumu kapatır (ekran yakalanmaz), süreç bekler: bir sonraki grab() oturumu yeniden açar."""
        if self.state != "ready" or self._cold:
            return
        reply = self._ask({"op": "idle"}, GRAB_TIMEOUT_S)
        if not reply.get("ok"):
            raise WgcError(str(reply.get("err") or "oturum kapatılamadı"))
        self._cold = True

    def stop(self) -> None:
        """Süreci kapatır, belleği bırakır. Birden çok kez çağrılabilir."""
        conn, self.conn = self.conn, None
        if conn is not None:
            with contextlib.suppress(Exception):
                _send(conn, {"op": "quit"})
            with contextlib.suppress(Exception):
                conn.close()
        proc, self.proc = self.proc, None
        if proc is not None:
            try:
                proc.wait(timeout=1.0)
            except Exception:  # noqa: BLE001 — kapanmadıysa (ya da bekleyemediysek) sonlandırılır
                with contextlib.suppress(Exception):
                    proc.kill()
                with contextlib.suppress(Exception):
                    proc.wait(timeout=1.0)
        listener, self._listener = self._listener, None
        thread, self._thread = self._thread, None
        if listener is not None:
            if thread is not None and thread.is_alive() and self._accepting:
                # Bağlantı bekleyen iş parçacığı accept()'te takılı (süreç hiç bağlanmadı): kendimiz bağlanıp onu
                # uyandırırız. Bağlanma ayrı bir iş parçacığında ve süreli: o sırada accept bitmişse el sıkışma
                # yanıtsız kalır, bu çağrı (ekran işçisi) onu beklemez.
                key = self._key

                def wake() -> None:
                    with contextlib.suppress(Exception):
                        connection.Client(listener.address, authkey=key).close()
                waker = threading.Thread(target=wake, name="wgc-uyandir", daemon=True)
                waker.start()
                waker.join(1.0)
            if thread is not None:
                thread.join(1.0)                  # (süreç sonlandırıldıysa bağlantısı kopar, iş parçacığı biter)
            with contextlib.suppress(Exception):
                listener.close()
        res, self._result = self._result, None
        if res is not None and res[0] == "ok" and res[1] is not conn:
            with contextlib.suppress(Exception):
                res[1].close()                    # (bağlantı kurulmuş ama poll() onu almadan kapanıyoruz)
        self._arr = None
        shm, self._shm = self._shm, None
        if shm is not None:
            with contextlib.suppress(Exception):
                shm.close()
            with contextlib.suppress(Exception):
                shm.unlink()
        if self.state != "failed":
            self.state = "yok"

    def describe(self) -> str:
        """Günlük için kısa durum: boyut, açılış süresi, çerçeve, sürümler."""
        parts = [f"{self.width}x{self.height}", f"hazır olması {self.ready_ms / 1000.0:.1f} sn"]
        if "acilis_ms" in self.info:
            parts.append(f"oturumun açılması {float(self.info['acilis_ms']):.0f} ms")
        border = self.info.get("cerceve")
        if border is not None:
            parts.append("sarı çerçeve ÇİZİLİYOR (bu Windows sürümünde kapatılamıyor)" if border else "çerçeve kapalı")
        if self.info.get("surum"):
            parts.append(str(self.info["surum"]))
        if self.info.get("dolayli"):
            parts.append(f"kare iki kopyayla alınıyor (doğrudan yol olmadı: {self.info['dolayli']})")
        if self.info.get("tek"):
            parts.append(f"bakış başına iki kopya (tek kopyalı yol olmadı: {self.info['tek']})")
        elif "tek" in self.info:
            parts.append("bakış başına tek kopya")
        if self.info.get("hiz"):
            parts.append(f"süreç: {self.info['hiz']}")
        return ", ".join(parts)

    def pid(self) -> int:
        """Yardımcı sürecin kimliği (rapor onun işlemci ve belleğini de ölçer); hazır değilse 0. Sürecin kendi
        bildirdiği kimliktir: sanal ortamdaki pythonw asıl Python'u ayrı bir süreç olarak açar, Popen'ın verdiği
        kimlik o aracınındır."""
        if self.state != "ready":
            return 0
        try:
            return int(self.info.get("pid") or 0)
        except (TypeError, ValueError):
            return 0

    def totals(self) -> dict:
        """Açılıştan beri toplamlar (günlükteki 30 saniyelik satır farklarını bunlardan alır)."""
        out = {"bakis": self.grabs, "kare": self.frames, "eski": self.stale, "kopya": self.copies,
               "ms": self.total_ms, "surec_ms": self.child_ms, "cpu_ms": self.cpu_ms, "hata": self.faults,
               "olcum": self.part_grabs, "kayip": self.lost, "cekirdek": dict(self.cores)}
        for name, value in zip(PARTS, self.part_ms):
            out["p_" + name] = value
        return out

    def summary(self) -> dict:
        """Rapor için sayılar (bkz. performans.py)."""
        n = max(1, self.grabs)
        out = {"bakis": self.grabs, "kare": self.frames, "eski": self.stale, "kopya": self.copies,
               "ms": round(self.total_ms / n, 1), "surec_ms": round(self.child_ms / n, 1),
               "cpu_ms": round(self.cpu_ms / n, 1), "hata": round(self.faults / n), "kayip": self.lost}
        if self.part_grabs:
            out["parca"] = {name: round(value / self.part_grabs, 1) for name, value in zip(PARTS, self.part_ms)}
        if self.cores:
            out["cekirdek"] = dict(self.cores)
        return out


def breakdown_text(parts: dict | None, cpu_ms: float, faults: float, cores: dict | None) -> str:
    """Günlük ve rapor için: yardımcı sürecin bir bakışta nereye zaman harcadığı (ortalamalar, ms).
    Hiçbir ölçüm yoksa (eski yardımcı süreç, sahte süreç) boş döner."""
    if not parts and not cores and not (cpu_ms and cpu_ms > 0) and not (faults and faults >= 1):
        return ""
    bits = []
    if parts:
        bits.append("kare alma %.1f + yeni kareyi bekleme %.1f + ekran kartından alma %.1f + belleğe kopya %.1f ms" % (
            float(parts.get("al") or 0.0), float(parts.get("bekle") or 0.0),
            float(parts.get("sahne") or 0.0) + float(parts.get("harita") or 0.0), float(parts.get("kopya") or 0.0)))
    bits.append("işlemci %.1f ms" % float(cpu_ms or 0.0))
    if faults and faults >= 1:
        bits.append("%d sayfa hatası" % round(faults))
    if cores:
        total = sum(int(v) for v in cores.values()) or 1
        top = sorted(cores.items(), key=lambda kv: (-int(kv[1]), int(kv[0])))[:3]
        bits.append("çekirdek " + ", ".join("%d (%%%d)" % (int(k), round(100 * int(v) / total)) for k, v in top))
    return "; ".join(bits)


if __name__ == "__main__":
    sys.exit(main())
