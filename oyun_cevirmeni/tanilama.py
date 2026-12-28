"""Açılışta otomatik tanılama: ekran sayısı, Windows sürümü ve ekran kartı. Bunlara göre en iyi ayarlar seçilir.
Ayarlar yalnızca ilk açılışta ve donanım değişince (ör. ikinci ekran takıldı, ekran kartı değişti) uygulanır; arada
kullanıcının yaptığı değişikliklere dokunulmaz."""
from __future__ import annotations

import importlib.util
import logging
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import edition

log = logging.getLogger(__name__)

WIN11_BUILD = 22000
CAPTURE_EXCLUDE_BUILD = 19041   # Windows 10 2004: çeviri katmanı ekran okumasından gizlenebiliyor
BIG_VRAM_MB, SMALL_VRAM_MB = 10000, 3500      # ekran kartı sınıflarının sınırları (bkz. _vram_class)
CREATE_NO_WINDOW = 0x08000000
GPU_CLASS_KEY = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
_VIRTUAL_ADAPTERS = ("microsoft basic", "microsoft remote", "parsec", "virtual", "citrix", "vmware",
                     "meta ", "spacedesk", "displaylink usb", "idd")


@dataclass
class Gpu:
    name: str
    vram_mb: int | None = None

    @property
    def nvidia(self) -> bool:
        return "nvidia" in self.name.lower()


@dataclass
class Diagnosis:
    build: int = 0
    display_version: str = ""
    screens: int = 1
    gpus: list[Gpu] = field(default_factory=list)
    dxgi: bool = False

    @property
    def nvidia(self) -> Gpu | None:
        return max((g for g in self.gpus if g.nvidia), key=lambda g: g.vram_mb or 0, default=None)

    @property
    def windows(self) -> str:
        return windows_label(self.build, self.display_version)


def gb(mb: int | None) -> str:
    if not mb:
        return "bellek bilinmiyor"
    value = mb / 1024
    return f"{value:.0f} GB" if value >= 3.5 else f"{value:.1f} GB"


def windows_label(build: int, display_version: str = "") -> str:
    if not build:
        return "Windows (sürüm okunamadı)"
    name = "Windows 11" if build >= WIN11_BUILD else "Windows 10"
    version = f" {display_version}" if display_version else ""
    return f"{name}{version} (derleme {build})"


def windows_version() -> tuple[int, str]:
    try:
        build = int(sys.getwindowsversion().build)
    except Exception:
        return 0, ""
    display = ""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion") as key:
            for value_name in ("DisplayVersion", "ReleaseId"):
                try:
                    display = str(winreg.QueryValueEx(key, value_name)[0])
                    break
                except OSError:
                    continue
    except Exception:
        pass
    return build, display


def _to_mb(value) -> int | None:
    if isinstance(value, (bytes, bytearray)):
        value = int.from_bytes(bytes(value[:8]), "little") if value else 0
    try:
        value = int(value)
    except (TypeError, ValueError):
        return None
    return value // (1024 * 1024) if value > 0 else None


def parse_gpus(entries) -> list[Gpu]:
    """(sürücü adı, bellek değeri) çiftlerinden gerçek ekran kartları: sanal bağdaştırıcılar ve tekrarlar atılır."""
    gpus: list[Gpu] = []
    seen = set()
    for name, memory in entries:
        name = str(name or "").strip()
        low = name.lower()
        if not name or any(tag in low for tag in _VIRTUAL_ADAPTERS):
            continue
        vram = _to_mb(memory)
        key = (low, vram)
        if key in seen:
            continue
        seen.add(key)
        gpus.append(Gpu(name, vram))
    return gpus


def registry_gpus() -> list[Gpu]:
    """Ekran kartları ve bellekleri Windows kayıt defterinden (hızlı; NVIDIA, AMD ve Intel için)."""
    try:
        import winreg
    except ImportError:
        return []
    entries = []
    try:
        root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, GPU_CLASS_KEY)
    except OSError:
        return []
    with root:
        for i in range(64):
            try:
                sub = winreg.EnumKey(root, i)
            except OSError:
                break
            if not sub.isdigit():
                continue
            try:
                with winreg.OpenKey(root, sub) as key:
                    name = _reg_value(winreg, key, "DriverDesc")
                    memory = _reg_value(winreg, key, "HardwareInformation.qwMemorySize")
                    if memory is None:
                        memory = _reg_value(winreg, key, "HardwareInformation.MemorySize")
            except OSError:
                continue
            entries.append((name, memory))
    return parse_gpus(entries)


def _reg_value(winreg, key, name):
    try:
        return winreg.QueryValueEx(key, name)[0]
    except OSError:
        return None


def parse_nvidia_smi(text: str) -> list[Gpu]:
    gpus = []
    for line in (text or "").splitlines():
        if "," not in line:
            continue
        name, _, memory = line.rpartition(",")
        name = name.strip()
        try:
            vram = int(float(memory.strip()))
        except ValueError:
            vram = None
        if name:
            gpus.append(Gpu(name if "nvidia" in name.lower() else f"NVIDIA {name}", vram))
    return gpus


def nvidia_smi() -> list[Gpu]:
    """NVIDIA kartlarının adı ve belleği (nvidia-smi sürücüyle gelir; kayıt defterinden daha doğru)."""
    exe = shutil.which("nvidia-smi")
    if not exe and os.name == "nt":
        candidate = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "nvidia-smi.exe"
        exe = str(candidate) if candidate.exists() else None
    if not exe:
        return []
    try:
        out = subprocess.run([exe, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=8,
                             creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0)
    except Exception as exc:
        log.info("nvidia-smi çalışmadı: %s", exc)
        return []
    return parse_nvidia_smi(out.stdout)


def diagnose(screens: int) -> Diagnosis:
    build, display = windows_version()
    gpus = registry_gpus()
    smi = nvidia_smi()
    if smi:
        gpus = [g for g in gpus if not g.nvidia] + smi
    diag = Diagnosis(build=build, display_version=display, screens=max(1, int(screens or 1)), gpus=gpus,
                     dxgi=importlib.util.find_spec("dxcam") is not None)
    # günlükte hangi sürümün çalıştığı görünsün
    from . import __version__
    log.info("Tanılama: %s %s · %s · %s · %s ekran · DXGI %s", edition.NAME, __version__, diag.windows,
             ", ".join(f"{g.name} {g.vram_mb} MB" for g in gpus) or "ekran kartı yok", diag.screens, diag.dxgi)
    return diag


def _vram_class(diag: Diagnosis) -> str:
    """Ekran kartının sınıfı (imza için). Ayarların hiçbiri artık buna bağlı değil, ama imzada
    durur: çıkarılsa kayıtlı imza tutmaz, program güncellenince ayarlar bir kez kendiliğinden değişirdi."""
    gpu = diag.nvidia
    if gpu is None:
        return "yok"
    if gpu.vram_mb is None:
        return "bilinmiyor"
    if gpu.vram_mb < SMALL_VRAM_MB:
        return "kucuk"
    return "orta" if gpu.vram_mb < BIG_VRAM_MB else "buyuk"


def signature(diag: Diagnosis) -> str:
    """Ayarları etkileyen donanım özeti: değişince en iyi ayarlar yeniden seçilir."""
    screens = "tek" if diag.screens <= 1 else "cok"
    return f"{edition.STAMP}|ekran:{screens}|nvidia:{_vram_class(diag)}"


def best_settings(diag: Diagnosis) -> tuple[dict, list[str]]:
    """(ayar yolu → değer, kullanıcıya gösterilecek açıklamalar)."""
    single = diag.screens <= 1
    # "3 satırlık pencere hep üstte kalsın" iki ekranlı bilgisayarda artık buradan AÇILMAZ: varsayılanı
    # kapalıdır, açan kullanıcıdır. Tek ekranda eskisi gibi
    # kapatılır: pencere oyunun üstünü örtmesin.
    settings = {"screen.capture_backend": "auto", "features.overlay": True}
    if single:
        settings["ui.mini_on_top"] = False
        notes = ["Tek ekran: çeviriler oyun ekranının üstünde gösterilir; küçük pencere oyunun arkasında kalır."]
    else:
        notes = [f"{diag.screens} ekran: çeviriler oyun ekranında ve yan ekrandaki küçük pencerede."]
    if diag.build and diag.build < CAPTURE_EXCLUDE_BUILD:
        notes.append(f"Windows 10'unuz eski (derleme {diag.build}): Windows Update ile güncelleyin, yoksa oyun "
                     "ekranındaki çeviri kutuları ekran okumasına karışabilir.")
    elif diag.build >= WIN11_BUILD:
        notes.append("Windows 11: Ayarlar > Sistem > Ekran > Grafik > \"Pencereli oyunlar için iyileştirmeler\"i "
                     "açmanız önerilir.")
    if not diag.dxgi:
        notes.append("Tam ekran yakalama modülü (DXGI) kurulu değil: tam ekrandaki oyunda görüntü siyah gelebilir. "
                     "kur.bat'ı bir kez daha çalıştırın.")
    return settings, notes


def apply(cfg, diag: Diagnosis, force: bool = False) -> tuple[dict, list[str], bool]:
    """En iyi ayarları uygular: ilk açılışta, donanım değişince ya da force ile. (değişenler, açıklamalar, uygulandı)"""
    settings, notes = best_settings(diag)
    sig = signature(diag)
    if not force and (not cfg.get("tanilama.otomatik", True) or cfg.get("tanilama.imza") == sig):
        return {}, notes, False
    changed = {}
    for path, value in settings.items():
        if cfg.get(path) != value:
            cfg.set(path, value, save=False)
            changed[path] = value
    cfg.set("tanilama.imza", sig, save=False)
    cfg.save()
    log.info("Otomatik ayar (%s): %s", sig, changed)
    return changed, notes, True


# Programın kurulu olduğu yerin TÜRÜ. Yolun kendisi yazılmaz (içinde Windows kullanıcı adı olur).
# Örnek: bir kurulum, arşivin içinden çalıştırıldığı için yarıda kaldı; günlükte yalnızca uzun bir
# geçici klasör yolu vardı. Tür günlüğün ve deneme paketinin başına yazılır.
STANDARD_FOLDERS = ("oyuncevirmeni", "versanda")
_PROFILE_FOLDERS = {"desktop": "Masaüstü", "downloads": "İndirilenler", "documents": "Belgeler"}


def install_kind(app_dir, env=None) -> str:
    """Kurulum yerinin türü: "olağan yer (C:\\OyunCevirmeni)", "geçici klasör (…)", "kullanıcı klasörü: Masaüstü" …"""
    import ntpath
    env = os.environ if env is None else env

    def norm(path) -> str:
        text = str(path or "").replace("/", "\\").strip()
        return ntpath.normcase(ntpath.normpath(text)).rstrip("\\") if text else ""

    path = norm(app_dir)
    if not path:
        return "bilinmiyor"

    def under(root) -> bool:
        root = norm(root)
        return bool(root) and (path == root or path.startswith(root + "\\"))

    if path.startswith("\\\\"):
        return "ağ klasörü"
    drive = ntpath.splitdrive(path)[0].upper()
    name = ntpath.basename(str(app_dir).replace("/", "\\").rstrip("\\"))
    system = norm(env.get("SystemDrive") or "C:")
    if any(path == f"{system}\\{folder}" for folder in STANDARD_FOLDERS):
        return f"olağan yer ({drive}\\{name})"
    if any(under(env.get(key)) for key in ("TEMP", "TMP")) or "\\rar$" in path or "\\temp\\" in path + "\\":
        return "geçici klasör (arşivin içinden çalıştırılmış olabilir: ayarlar kalıcı olmaz)"
    local = norm(env.get("LOCALAPPDATA"))
    if local and any(path == f"{local}\\{folder}" for folder in STANDARD_FOLDERS):
        return "yedek kurulum yeri (kullanıcının uygulama verileri klasörü)"
    depth = max(0, len([p for p in path.split("\\") if p]) - 1)
    if any(under(env.get(key)) for key in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")) \
            or "\\onedrive" in path:
        return "OneDrive klasörü (bulutla eşitlenen klasör)"
    profile = norm(env.get("USERPROFILE"))
    if under(profile) and path != profile:
        first = path[len(profile) + 1:].split("\\")[0]
        return f"kullanıcı klasörü: {_PROFILE_FOLDERS.get(first, 'başka bir klasör')}"
    if any(under(env.get(key)) for key in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432")):
        return "Program Files altında (yazma izni olmayabilir)"
    if under(env.get("SystemRoot")):
        return "Windows klasörü altında"
    if not drive:
        return "başka bir klasör"
    return f"{drive} sürücüsünde başka bir klasör ({depth} klasör içeride)"


def report_lines(diag: Diagnosis) -> list[str]:
    lines = [diag.windows]
    if diag.gpus:
        lines.extend(f"Ekran kartı: {g.name} · {gb(g.vram_mb)}" for g in diag.gpus)
    else:
        lines.append("Ekran kartı: bulunamadı")
    lines.append(f"Ekran sayısı: {diag.screens}")
    lines.append("Tam ekran yakalama (DXGI): " + ("hazır" if diag.dxgi else "kurulu değil"))
    return lines
