"""FPS deneyinin WGC (Windows Graphics Capture) adımları: ayrı süreçte çalışır (bkz. deney.py, WgcChild).

    pythonw -m oyun_cevirmeni.deney_wgc <kip> <saniyede bakış> <süre sn> <en az kare aralığı ms> <başla dosyası>
                                        <sonuç dosyası>

Kipler:
    ekran    ana ekranı yakalar, saniyede <bakış> kez görüntüyü belleğe kopyalar (canlı çeviri böyle çalışırdı)
    pencere  yalnızca oyunun PENCERESİNİ yakalar (çeviri penceresi görüntüye girmez); pencere ekranı kaplamalı
    say      oyunun penceresine gelen kareleri SAYAR (görüntü kopyalanmaz): FPS sayacı 55 gösterirken pencereye
             saniyede ~110 kare geliyorsa düşüş yalnızca sayaçtadır

Oyunun pencere numarası "başla" dosyasının içinde gelir (deney başlarken öndeki pencere).

Neden ayrı süreç ve ayrı paket klasörü: WGC için dxcam'ın "winrt" arka ucu ve winrt-Windows.Graphics.Capture
paketleri gerekir. Program Windows OCR için winrt paketlerinin başka bir sürümünü kullanıyor; aynı ortama kurmak
OCR'ı bozardı. kur.bat bu paketleri program klasöründeki "wgc_paketleri" klasörüne kurar; yalnızca bu süreç onları
yükler; çökerse yalnızca bu süreç gider, deney sürer.

Süreç deneyin başında açılır, kitaplıkları yükler ve "başla" dosyasının oluşmasını bekler (konsolsuz pythonw'da
standart giriş/çıkış olmayabilir: haberleşme dosyayla). Sonra süre boyunca yakalar/sayar ve ölçüleri sonuç dosyasına
JSON olarak yazar.
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import time
from pathlib import Path

WAIT_GO_S = 600.0       # başla işareti bu kadar sürede gelmezse süreç kendiliğinden kapanır (yetim kalmasın)
SETTLE_S = 2.0
MODES = ("ekran", "pencere", "say")
COUNT_POOL = 4          # "say" kipinde kare havuzu: sayan döngü bir an gecikirse kare kaçmasın
COUNT_WAIT_MS = 8       # ... yeni kare en çok bu kadar beklenir (döngü boşa dönmesin)


def capture(cam, rate: float, seconds: float, clock=time.monotonic, sleep=time.sleep) -> dict:
    """cam.grab() ile süre boyunca saniyede rate kez bakar; ölçüleri döndürür (deney.Experiment.line biçiminde)."""
    out = {"bakis": 0, "yeni_kare": 0, "ms": 0.0, "en_uzun_ms": 0.0, "islemci_ms": 0.0, "ilk_ms": [], "hata": "",
           "hata_sayisi": 0}
    period = 1.0 / max(0.1, rate)
    started = next_t = clock()
    end = started + seconds
    while True:
        now = clock()
        if now >= end:
            break
        if now < next_t:
            sleep(min(next_t - now, end - now, 0.05))
            continue
        t, c = clock(), time.thread_time()
        try:
            frame = cam.grab()
        except Exception as exc:  # noqa: BLE001
            frame = None
            out["hata_sayisi"] += 1
            out["hata"] = str(exc)
            if out["hata_sayisi"] >= 5:
                break
        took = (clock() - t) * 1000.0
        out["bakis"] += 1
        out["olculen"] = out["bakis"]
        out["yeni_kare"] += frame is not None
        out["ms"] += took
        out["en_uzun_ms"] = max(out["en_uzun_ms"], took)
        out["islemci_ms"] += (time.thread_time() - c) * 1000.0
        if t - started < SETTLE_S:
            out["ilk_ms"].append(round(took, 1))
        next_t = max(next_t + period, clock())       # (geride kaldıysa bakışlar yığılmasın)
    return out


def count(dup, seconds: float, clock=time.monotonic, sleep=time.sleep, settle: float = SETTLE_S) -> dict:
    """Yakalama oturumuna gelen kareleri sayar (dup: dxcam'ın WGC çoğaltıcısı; görüntü belleğe kopyalanmaz).
    İlk `settle` saniye sayılmaz (oturum açılırken FPS sayacı da oynar). Sonuç: kare_sn (saniyedeki kare), kare,
    say_sn (sayılan süre), en_uzun_ara_ms (iki kare arasındaki en uzun süre)."""
    out = {"kare": 0, "say_sn": 0.0, "kare_sn": None, "en_uzun_ara_ms": 0.0, "dongu": 0, "hata": "",
           "hata_sayisi": 0, "islemci_ms": 0.0}
    started = clock()
    end = started + seconds
    settle_end = started + min(settle, seconds / 3.0)
    first = last = None
    cpu = time.thread_time()
    while True:
        now = clock()
        if now >= end:
            break
        out["dongu"] += 1
        try:
            ok = dup.update_frame(wait_for_frame=True)
        except Exception as exc:  # noqa: BLE001
            ok = False
            out["hata"] = str(exc)
        if not ok:
            out["hata_sayisi"] += 1
            if out["hata_sayisi"] >= 50:
                out["hata"] = out["hata"] or "kare alınamadı"
                break
            sleep(0.005)
            continue
        if not getattr(dup, "updated", False):
            continue                                 # (yeni kare yok: update_frame kısa bir süre bekledi)
        got = max(1, int(getattr(dup, "accumulated_frames", 1) or 1))
        now = clock()
        with contextlib.suppress(Exception):
            dup.release_frame()
        if now < settle_end:
            continue
        if first is None:
            first = last = now                       # (sayım bu kareden SONRA gelenlerle başlar)
            continue
        out["kare"] += got
        out["en_uzun_ara_ms"] = max(out["en_uzun_ara_ms"], (now - last) * 1000.0)
        last = now
    out["islemci_ms"] = round((time.thread_time() - cpu) * 1000.0, 1)
    if first is not None and last is not None and last - first >= 0.5:
        out["say_sn"] = round(last - first, 3)
        out["kare_sn"] = round(out["kare"] / (last - first), 1)
    elif not out["hata"]:
        out["hata"] = "pencereye kare gelmedi (oyun durmuş, küçültülmüş ya da pencere yakalanamıyor olabilir)"
    out["en_uzun_ara_ms"] = round(out["en_uzun_ara_ms"], 1)
    return out


def use_window(hwnd: int, any_size: bool = False) -> None:
    """dxcam'ın WGC arka ucu yalnızca EKRAN yakalar. Yakalanacak öğe olarak oyunun penceresi verilir: dxcam ekran
    için öğe isterken pencereninki döner. any_size: karenin boyutu ekranınkiyle karşılaştırılmaz ("say" kipi
    görüntüyü kopyalamaz; boyut önemsizdir)."""
    import dataclasses
    import importlib

    from dxcam.core import winrt_duplicator as wd

    create_for_window = importlib.import_module("winrt.windows.graphics.capture.interop").create_for_window
    original = wd._WinRTCaptureBindings.load

    def load():
        return dataclasses.replace(original(), create_for_monitor=lambda _monitor: create_for_window(int(hwnd)))

    wd._WinRTCaptureBindings.load = staticmethod(load)
    if any_size:
        wd.WinRTDuplicator._frame_size_mismatch = lambda _self, _frame: False


def read_hwnd(go_path: str) -> int:
    """"Başla" dosyasındaki pencere numarası (yoksa ya da okunamazsa 0)."""
    try:
        with open(go_path, encoding="ascii") as fh:
            return int((fh.read() or "0").strip() or 0)
    except (OSError, ValueError):
        return 0


def item_size(cam) -> tuple[int, int] | None:
    """Yakalanan öğenin (pencerenin) boyutu; öğrenilemezse None."""
    try:
        size = cam._duplicator._capture_item.size
        return int(size.width), int(size.height)
    except Exception:  # noqa: BLE001
        return None


def isolate_winrt(extra: Path) -> bool:
    """Bu süreçte "winrt" paketleri YALNIZCA extra klasöründen yüklensin. "winrt" bir ad alanı paketidir (klasörleri
    birleşir): yalnızca yolun başına eklemek yetmez, programın kendi ortamındaki (başka sürüm olabilen) winrt
    parçaları da görünür kalırdı. Ad alanı elle, tek klasörle kurulur."""
    pkg = extra / "winrt"
    if not pkg.is_dir():
        return False
    import types
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))               # (winrt'in bağımlılıkları da buradan: typing_extensions)
    for name in [n for n in sys.modules if n == "winrt" or n.startswith("winrt.")]:
        del sys.modules[name]
    module = types.ModuleType("winrt")
    module.__path__ = [str(pkg)]
    module.__package__ = "winrt"
    sys.modules["winrt"] = module
    return True


def run(mode: str, rate: float, seconds: float, min_ms: int, go_path: str, clock=time.monotonic,
        sleep=time.sleep) -> dict:
    if mode not in MODES:
        return {"hata": f"bilinmeyen kip: {mode}"}
    if not isolate_winrt(Path(__file__).resolve().parent.parent / "wgc_paketleri"):
        return {"hata": "WGC paketleri kurulu değil (kur.bat kurar: wgc_paketleri klasörü)"}
    os.environ["DXCAM_WINRT_BORDER_REQUIRED"] = "0"   # yakalanan ekranın çevresine sarı çerçeve çizilmesin
    os.environ["DXCAM_WINRT_CURSOR_CAPTURE"] = "0"
    if min_ms > 0:
        os.environ["DXCAM_WINRT_MIN_UPDATE_INTERVAL_MS"] = str(int(min_ms))
    else:
        os.environ.pop("DXCAM_WINRT_MIN_UPDATE_INTERVAL_MS", None)
    if mode == "say":
        os.environ["DXCAM_WINRT_FRAME_POOL_SIZE"] = str(COUNT_POOL)
        os.environ["DXCAM_WINRT_FRAME_WAIT_MS"] = str(COUNT_WAIT_MS)
    if "comtypes" not in sys.modules:
        sys.coinit_flags = 0                         # COM çok iş parçacıklı kipte (ana programdaki gibi)
    import dxcam

    deadline = clock() + WAIT_GO_S
    while not os.path.exists(go_path):
        if clock() > deadline:
            return {"hata": "başla işareti gelmedi"}
        sleep(0.01)
    opened = clock()
    hwnd = 0
    if mode != "ekran":
        hwnd = read_hwnd(go_path)
        if not hwnd:
            return {"hata": "oyunun penceresi bilinmiyor (deney başlarken önde pencere yoktu)"}
        use_window(hwnd, any_size=mode == "say")
    cam = dxcam.create(backend="winrt", output_color="BGRA")
    if cam is None:
        return {"hata": "dxcam (winrt) başlatılamadı"}
    try:
        open_ms = (clock() - opened) * 1000.0
        try:
            border = not bool(cam._duplicator._session.is_border_required)
        except Exception:  # noqa: BLE001
            border = None
        left = max(0.2, seconds - open_ms / 1000.0)
        size = item_size(cam) if mode != "ekran" else None
        if mode == "say":
            out = count(cam._duplicator, left, clock, sleep)
        elif mode == "pencere" and size is not None and size != (int(cam.width), int(cam.height)):
            # dxcam görüntüyü ekran boyutunda kopyalar: pencere ekranı kaplamıyorsa bu adım ölçülemez
            out = {"hata": (f"oyunun penceresi ({size[0]}x{size[1]}) ekranı ({cam.width}x{cam.height}) kaplamıyor: "
                            "bu adım yalnızca \"pencereli tam ekran\"da ölçülür")}
        else:
            out = capture(cam, rate, left, clock, sleep)
        out.update(arka_uc="WGC", kip=mode, sinir=border, min_ms=int(min_ms), acilis_ms=round(open_ms, 1))
        if size is not None:
            out["pencere_boyut"] = list(size)
        with contextlib.suppress(Exception):         # (sürüm bilgisi bir ek; alınamazsa sonuç yine yazılır)
            from importlib.metadata import version
            out["surum"] = f"dxcam {version('dxcam')}, winrt-runtime {version('winrt-runtime')}"
        return out
    finally:
        with contextlib.suppress(Exception):
            cam.release()


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 6:
        return 2
    result_path = args[5]
    try:
        out = run(args[0], float(args[1]), float(args[2]), int(args[3]), args[4])
    except BaseException as exc:  # noqa: BLE001 — her hata sonuç dosyasına: deney nedenini günlüğe yazsın
        out = {"hata": f"{type(exc).__name__}: {exc}"}
    try:
        tmp = result_path + ".yaz"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False)
        os.replace(tmp, result_path)
    except OSError:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
