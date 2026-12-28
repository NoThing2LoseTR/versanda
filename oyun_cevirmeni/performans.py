"""Performans raporu: program bilgisayarı ne kadar kullanıyor, çeviriler ne kadar sürüyor, ekrana kaç kare geliyor.

Amaç: çevrim içi (Google) ve çevrim dışı (bilgisayardaki model) çeviri ayrı ayrı denenebilsin; programın FPS'e ve
donanıma yükü bir raporda görülebilsin.

Arka planda 2 saniyede bir ölçüm alınır ve o anki duruma göre (çeviri kipi, canlı ekran çevirisi açık mı)
bölümlere toplanır. Rapor program klasöründeki performans_raporu.txt dosyasına yazılır (dakikada bir, kapanırken ve
ayarlar penceresindeki düğmeyle). Ölçümlerin hepsi "olursa": biri alınamazsa raporda "ölçülemedi" yazar, program
etkilenmez.

  - Programın işlemci kullanımı: time.process_time (bütün iş parçacıkları, yerel kütüphaneler dahil).
  - Yakalama yardımcı süreci: canlı çeviride ekranı ayrı bir süreç yakalar (WGC, bkz. yakala_wgc.py). Onun
    işlemci süresi (GetProcessTimes) ve belleği programınkine dahil değildir; ayrıca ölçülür ve raporda hem tek
    başına hem programla birlikte yazılır. Ölçülmezse: yakalama o sürece taşındığı için programın işlemci
    kullanımı olduğundan düşük görünür. Ölçülemezse raporda o satır çıkmaz.
  - Bilgisayarın işlemci ve bellek kullanımı: GetSystemTimes, GlobalMemoryStatusEx; programın belleği:
    GetProcessMemoryInfo.
  - Ekran kartı: toplam kullanım, bellek, sıcaklık NVIDIA'nın nvml.dll'inden; programın ve öndeki oyunun payı
    Windows'un "GPU Engine" / "GPU Process Memory" sayaçlarından (Görev Yöneticisi'nin kullandığı sayaçlar).
  - Ekrana gelen kare: ekran yakalama (DXGI) her bakışta Windows'un o ekranı kaç kez yenilediğini bildirir; canlı
    ekran çevirisi açıkken bunların toplamından "ekrana gelen kare/sn" çıkar. BU OYUNUN FPS'İ DEĞİLDİR:
    çeviri şeritleri ve öteki pencereler de ekranı yeniler.
  - Ekran kartını kullanan öteki programlar: aynı Windows sayaçlarından, oyun ve bu program dışındakiler.
"""
from __future__ import annotations

import collections
import ctypes
import logging
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

REPORT_FILE = "performans_raporu.txt"
CREATE_NO_WINDOW = 0x08000000


# --- Windows ölçümleri ---------------------------------------------------------------------------------------------

class _FILETIME(ctypes.Structure):
    _fields_ = [("lo", ctypes.c_uint32), ("hi", ctypes.c_uint32)]

    def value(self) -> int:
        return (int(self.hi) << 32) | int(self.lo)


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_uint32), ("dwMemoryLoad", ctypes.c_uint32),
                ("ullTotalPhys", ctypes.c_uint64), ("ullAvailPhys", ctypes.c_uint64),
                ("ullTotalPageFile", ctypes.c_uint64), ("ullAvailPageFile", ctypes.c_uint64),
                ("ullTotalVirtual", ctypes.c_uint64), ("ullAvailVirtual", ctypes.c_uint64),
                ("ullAvailExtendedVirtual", ctypes.c_uint64)]


class _PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_uint32), ("PageFaultCount", ctypes.c_uint32),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
                ("PrivateUsage", ctypes.c_size_t)]


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", ctypes.c_uint32), ("cntUsage", ctypes.c_uint32), ("th32ProcessID", ctypes.c_uint32),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", ctypes.c_uint32),
                ("cntThreads", ctypes.c_uint32), ("th32ParentProcessID", ctypes.c_uint32),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", ctypes.c_uint32),
                ("szExeFile", ctypes.c_wchar * 260)]


class SystemSampler:
    """İşlemci ve bellek ölçümleri (Windows). Windows dışında ya da hata olursa None döner."""

    def __init__(self):
        self.errors: dict[str, str] = {}
        self._k32 = None
        if sys.platform == "win32":
            try:
                self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                self._k32.GetCurrentProcess.restype = ctypes.c_void_p
                self._k32.OpenProcess.restype = ctypes.c_void_p
                self._k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
                self._k32.CloseHandle.argtypes = [ctypes.c_void_p]
                self._k32.K32GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
                self._k32.GetProcessTimes.argtypes = [ctypes.c_void_p] * 5
                self._k32.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_wchar_p,
                                                                 ctypes.POINTER(ctypes.c_uint32)]
                self._u32 = ctypes.WinDLL("user32", use_last_error=True)
                self._u32.GetForegroundWindow.restype = ctypes.c_void_p
                self._u32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
            except Exception as exc:
                self.errors["kernel32"] = str(exc)
                self._k32 = None

    def _fail(self, name: str, exc: Exception) -> None:
        if name not in self.errors:
            self.errors[name] = str(exc)
            log.debug("Performans ölçümü alınamadı (%s): %s", name, exc)

    @staticmethod
    def process_cpu_seconds() -> float:
        return time.process_time()

    def system_cpu_times(self) -> tuple[float, float] | None:
        """(boşta, toplam) işlemci süresi, saniye (bütün çekirdeklerin toplamı)."""
        if self._k32 is None:
            return None
        try:
            idle, kernel, user = _FILETIME(), _FILETIME(), _FILETIME()
            if not self._k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
                raise OSError(ctypes.get_last_error())
            return idle.value() / 1e7, (kernel.value() + user.value()) / 1e7   # (çekirdek süresi boştayı da içerir)
        except Exception as exc:
            self._fail("işlemci", exc)
            return None

    def process_memory(self) -> tuple[int, int] | None:
        """(kullanılan bellek, programa ayrılan bellek) bayt."""
        if self._k32 is None:
            return None
        try:
            pmc = _PROCESS_MEMORY_COUNTERS_EX()
            pmc.cb = ctypes.sizeof(pmc)
            if not self._k32.K32GetProcessMemoryInfo(self._k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
                raise OSError(ctypes.get_last_error())
            return int(pmc.WorkingSetSize), int(pmc.PrivateUsage)
        except Exception as exc:
            self._fail("program belleği", exc)
            return None

    def process_usage(self, pid: int) -> tuple[float, int] | None:
        """Başka bir sürecin (yakalama yardımcı süreci) (kullandığı işlemci süresi sn, kullandığı bellek bayt).
        Süreç artık yoksa ya da ölçülemiyorsa None."""
        if self._k32 is None or not pid:
            return None
        try:
            # PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ (bellek için); olmazsa yalnız ilki (süre yine alınır)
            handle = self._k32.OpenProcess(0x1000 | 0x0010, 0, int(pid)) or self._k32.OpenProcess(0x1000, 0, int(pid))
            if not handle:
                return None                       # süreç kapanmış (ya da açılamıyor): bu ölçüm yok
            try:
                times = [_FILETIME() for _ in range(4)]             # başlangıç, bitiş, çekirdek, kullanıcı
                if not self._k32.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
                    raise OSError(ctypes.get_last_error())
                pmc = _PROCESS_MEMORY_COUNTERS_EX()
                pmc.cb = ctypes.sizeof(pmc)
                memory = 0
                if self._k32.K32GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
                    memory = int(pmc.WorkingSetSize)
                return (times[2].value() + times[3].value()) / 1e7, memory
            finally:
                self._k32.CloseHandle(handle)
        except Exception as exc:
            self._fail("yardımcı süreç", exc)
            return None

    def system_memory(self) -> tuple[int, int] | None:
        """(toplam, boş) fiziksel bellek, bayt."""
        if self._k32 is None:
            return None
        try:
            ms = _MEMORYSTATUSEX()
            ms.dwLength = ctypes.sizeof(ms)
            if not self._k32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                raise OSError(ctypes.get_last_error())
            return int(ms.ullTotalPhys), int(ms.ullAvailPhys)
        except Exception as exc:
            self._fail("bellek", exc)
            return None

    def process_names(self) -> dict[int, str]:
        """Çalışan süreçlerin adları (pid → "dwm.exe"). Süreçler açılmaz (Windows'un kendi süreçleri açılamaz):
        Windows'un süreç listesi okunur. Yalnızca ad; yol ya da pencere başlığı alınmaz."""
        if self._k32 is None:
            return {}
        out: dict[int, str] = {}
        try:
            snap_fn = self._k32.CreateToolhelp32Snapshot
            snap_fn.restype = ctypes.c_void_p
            snap_fn.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
            first, nxt = self._k32.Process32FirstW, self._k32.Process32NextW
            first.argtypes = nxt.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
            handle = snap_fn(0x00000002, 0)                     # TH32CS_SNAPPROCESS
            if not handle or handle == ctypes.c_void_p(-1).value:
                raise OSError(ctypes.get_last_error())
            try:
                entry = _PROCESSENTRY32W()
                entry.dwSize = ctypes.sizeof(entry)
                ok = first(handle, ctypes.byref(entry))
                while ok:
                    out[int(entry.th32ProcessID)] = str(entry.szExeFile)
                    ok = nxt(handle, ctypes.byref(entry))
            finally:
                self._k32.CloseHandle(handle)
        except Exception as exc:  # noqa: BLE001 — ölçüm yardımcısı: hiçbir koşulda programı durdurmamalı
            self._fail("süreç adları", exc)
        return out

    def foreground(self) -> tuple[int, str] | None:
        """Öndeki pencerenin (oyunun) süreç kimliği ve program adı."""
        if self._k32 is None:
            return None
        try:
            hwnd = self._u32.GetForegroundWindow()
            if not hwnd:
                return None
            pid = ctypes.c_uint32(0)
            self._u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if not pid.value:
                return None
            name = ""
            handle = self._k32.OpenProcess(0x1000, 0, pid.value)   # PROCESS_QUERY_LIMITED_INFORMATION
            if handle:
                try:
                    buf = ctypes.create_unicode_buffer(520)
                    size = ctypes.c_uint32(520)
                    if self._k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                        name = os.path.basename(buf.value)
                finally:
                    self._k32.CloseHandle(handle)
            return int(pid.value), name
        except Exception as exc:
            self._fail("öndeki program", exc)
            return None


class _NvmlUtil(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class _NvmlMemory(ctypes.Structure):
    _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]


class GpuSampler:
    """Ekran kartı ölçümleri. Toplam kullanım/bellek/sıcaklık: NVIDIA nvml.dll (yoksa nvidia-smi, seyrek).
    Süreç başına kullanım ve bellek: Windows'un GPU sayaçları (pywin32'nin win32pdh'i; her marka kart)."""

    def __init__(self):
        self.errors: dict[str, str] = {}
        self.sources: list[str] = []
        self.name = ""
        self._nvml = None
        self._handle = None
        self._smi: str | None = None
        self._smi_last: tuple[float, dict | None] = (0.0, None)
        self._pdh = None
        self._pdh_query = None
        self._pdh_util = None
        self._pdh_mem = None
        self._pdh_fails = 0
        self._pdh_mem_fails = 0
        self._last_util: dict = {}       # son ölçümün süreç/motor sayaçları (bkz. other_processes)
        if sys.platform == "win32":
            self._init_nvml()
            self._init_pdh()

    def _init_nvml(self) -> None:
        try:
            root = os.environ.get("SystemRoot") or r"C:\Windows"
            lib = None
            for path in (os.path.join(root, "System32", "nvml.dll"), "nvml.dll"):
                try:
                    lib = ctypes.CDLL(path)
                    break
                except OSError:
                    continue
            if lib is None:
                raise OSError("nvml.dll bulunamadı (NVIDIA kartı yok ya da sürücü eski)")
            if lib.nvmlInit_v2() != 0:
                raise OSError("nvmlInit başarısız")
            count = ctypes.c_uint(0)
            if lib.nvmlDeviceGetCount_v2(ctypes.byref(count)) != 0 or not count.value:
                raise OSError("NVIDIA kartı bulunamadı")
            best, best_mem = None, -1
            for i in range(count.value):                       # birden çok kart varsa belleği en büyük olan
                handle = ctypes.c_void_p()
                if lib.nvmlDeviceGetHandleByIndex_v2(ctypes.c_uint(i), ctypes.byref(handle)) != 0:
                    continue
                mem = _NvmlMemory()
                if lib.nvmlDeviceGetMemoryInfo(handle, ctypes.byref(mem)) == 0 and int(mem.total) > best_mem:
                    best, best_mem = handle, int(mem.total)
            if best is None:
                raise OSError("NVIDIA kartı okunamadı")
            buf = ctypes.create_string_buffer(96)
            if lib.nvmlDeviceGetName(best, buf, ctypes.c_uint(96)) == 0:
                self.name = buf.value.decode("utf-8", "replace")
            self._nvml, self._handle = lib, best
            self.sources.append("nvml")
        except Exception as exc:
            self.errors["nvml"] = str(exc)
            self._nvml = None
            try:
                import shutil
                exe = shutil.which("nvidia-smi")
                if not exe:
                    cand = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "nvidia-smi.exe"
                    exe = str(cand) if cand.exists() else None
                self._smi = exe
                if exe:
                    self.sources.append("nvidia-smi")
            except Exception:
                self._smi = None

    def _init_pdh(self) -> None:
        try:
            import win32pdh
            query = win32pdh.OpenQuery()
            # İngilizce adla eklenir: Türkçe Windows'ta sayaç adları çevrilmiştir
            add = getattr(win32pdh, "AddEnglishCounter", None) or win32pdh.AddCounter
            self._pdh_util = add(query, r"\GPU Engine(*)\Utilization Percentage")
            try:
                self._pdh_mem = add(query, r"\GPU Process Memory(*)\Dedicated Usage")
            except Exception as exc:
                self.errors["pdh bellek"] = str(exc)
                self._pdh_mem = None
            win32pdh.CollectQueryData(query)
            self._pdh, self._pdh_query = win32pdh, query
            self.sources.append("windows sayaçları")
        except Exception as exc:
            self.errors["pdh"] = str(exc)
            self._pdh = None

    def totals(self) -> dict | None:
        """{"kullanim": %, "bellek": MB, "bellek_toplam": MB, "sicaklik": °C} ya da None."""
        if self._nvml is not None:
            try:
                util, mem, temp = _NvmlUtil(), _NvmlMemory(), ctypes.c_uint(0)
                out: dict = {}
                if self._nvml.nvmlDeviceGetUtilizationRates(self._handle, ctypes.byref(util)) == 0:
                    out["kullanim"] = float(util.gpu)
                if self._nvml.nvmlDeviceGetMemoryInfo(self._handle, ctypes.byref(mem)) == 0:
                    out["bellek"] = mem.used / 1048576.0
                    out["bellek_toplam"] = mem.total / 1048576.0
                if self._nvml.nvmlDeviceGetTemperature(self._handle, ctypes.c_int(0), ctypes.byref(temp)) == 0:
                    out["sicaklik"] = float(temp.value)
                return out or None
            except Exception as exc:
                self.errors.setdefault("nvml okuma", str(exc))
                return None
        if self._smi:
            now = time.monotonic()
            if now - self._smi_last[0] < 10.0:       # ayrı program çalıştırmak pahalı: 10 sn'de bir
                return self._smi_last[1]
            value = None
            try:
                out = subprocess.run([self._smi, "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu",
                                      "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5,
                                     creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0)
                value = parse_smi_line((out.stdout or "").splitlines()[0])
            except Exception as exc:
                self.errors.setdefault("nvidia-smi", str(exc))
            self._smi_last = (now, value)
            return value
        return None

    def per_process(self, pids: list[int]) -> dict[int, dict]:
        """Süreç başına {"kullanim": %, "bellek": MB} (Windows GPU sayaçları)."""
        if self._pdh is None:
            return {}
        try:
            self._pdh.CollectQueryData(self._pdh_query)
            util = self._pdh.GetFormattedCounterArray(self._pdh_util, self._pdh.PDH_FMT_DOUBLE)
            mem = {}
            if self._pdh_mem is not None:
                try:
                    mem = self._pdh.GetFormattedCounterArray(self._pdh_mem, self._pdh.PDH_FMT_DOUBLE)
                except Exception as exc:
                    self._pdh_mem_fails += 1
                    if self._pdh_mem_fails >= 5:
                        self.errors["windows sayaçları (bellek)"] = str(exc)
            self._pdh_fails = 0
            self.errors.pop("windows sayaçları", None)
            self._last_util = util
            return per_process_gpu(util, mem, pids)
        except Exception as exc:              # ilk ölçümde ve yeni süreç başlarken geçici olarak olabilir
            self._pdh_fails += 1
            self._last_util = {}
            if self._pdh_fails >= 5:
                self.errors["windows sayaçları"] = str(exc)
            return {}

    def other_processes(self, exclude) -> dict[int, float]:
        """Son ölçümde ekran kartını kullanan ÖTEKİ süreçler (pid → %). per_process'ten sonra çağrılır."""
        skip = {int(pid) for pid in exclude}
        return {pid: used for pid, used in gpu_by_process(self._last_util).items() if pid not in skip}

    def other_engines(self, exclude) -> dict[int, tuple[float, str]]:
        """other_processes gibi; değerler (%, en yoğun motorun adı)."""
        skip = {int(pid) for pid in exclude}
        return {pid: pair for pid, pair in gpu_engines_by_process(self._last_util).items() if pid not in skip}


def parse_smi_line(line: str) -> dict | None:
    """nvidia-smi'nin "kullanım, bellek, toplam bellek, sıcaklık" satırı."""
    parts = [p.strip() for p in (line or "").split(",")]
    if len(parts) < 4:
        return None
    out = {}
    for key, raw in zip(("kullanim", "bellek", "bellek_toplam", "sicaklik"), parts):
        try:
            out[key] = float(raw)
        except ValueError:
            pass
    return out or None


_PID_TAG = re.compile(r"pid_(\d+)_")
OTHER_GPU_FLOOR = 0.5      # bir ölçümde bundan az kullanan süreç sayılmaz (%)


def gpu_engines_by_process(util: dict) -> dict[int, tuple[float, str]]:
    """Windows GPU sayaçlarından her sürecin ekran kartı kullanımı (pid → (%, motor)): per_process_gpu'daki gibi
    sürecin motorlarından (3D, Copy, VideoEncode…) en yoğununun yüzdesi ve o motorun adı. Boşta duranlar
    (OTHER_GPU_FLOOR altı) dönmez. Motor adı önemli: bir raporda nvcontainer.exe %43 görünüyordu; bu oyunun
    çizimiyle yarışan bir iş mi (3D), yoksa NVIDIA'nın video kaydı mı (VideoEncode), yüzdeden anlaşılmıyordu."""
    engines: dict[int, dict[str, float]] = {}
    for name, value in (util or {}).items():
        found = _PID_TAG.match(str(name))
        if not found:
            continue
        engine = str(name).rsplit("engtype_", 1)[-1] if "engtype_" in str(name) else "?"
        per = engines.setdefault(int(found.group(1)), collections.defaultdict(float))
        per[engine] += float(value or 0.0)
    out = {}
    for pid, per in engines.items():
        if not per:
            continue
        engine, used = max(per.items(), key=lambda kv: kv[1])
        used = min(100.0, used)
        if used >= OTHER_GPU_FLOOR:
            out[pid] = (used, engine)
    return out


def gpu_by_process(util: dict) -> dict[int, float]:
    """gpu_engines_by_process'in yalnızca yüzdeleri (pid → %)."""
    return {pid: used for pid, (used, _engine) in gpu_engines_by_process(util).items()}


def per_process_gpu(util: dict, mem: dict, pids: list[int]) -> dict[int, dict]:
    """Windows GPU sayaçlarının örnek adlarından ("pid_1234_luid_…_engtype_3D") süreç başına toplam.
    Kullanım: sürecin motorlarından (3D, Cuda, Copy…) en yoğununun yüzdesi (Görev Yöneticisi de böyle gösterir)."""
    out: dict[int, dict] = {}
    for pid in pids:
        tag = f"pid_{int(pid)}_"
        by_engine: dict[str, float] = collections.defaultdict(float)
        for name, value in (util or {}).items():
            if str(name).startswith(tag):
                engine = str(name).rsplit("engtype_", 1)[-1] if "engtype_" in str(name) else "?"
                by_engine[engine] += float(value or 0.0)
        used = sum(float(v or 0.0) for name, v in (mem or {}).items() if str(name).startswith(tag))
        if by_engine or used:
            out[int(pid)] = {"kullanim": min(100.0, max(by_engine.values(), default=0.0)),
                             "bellek": used / 1048576.0}
    return out


# --- toplama ve rapor ------------------------------------------------------------------------------------------------

def _n(value: float | None, digits: int = 0, unit: str = "") -> str:
    """Sayı, Türkçe ondalık virgülle; None ise "ölçülemedi"."""
    if value is None:
        return "ölçülemedi"
    text = f"{value:.{digits}f}".replace(".", ",")
    return text + unit


def _duration(seconds: float) -> str:
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds} sn"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} dk {sec} sn"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} sa {minutes} dk"


class Stat:
    """Bir ölçümün ortalaması, en küçüğü, en büyüğü (süreyle ağırlıklı)."""

    __slots__ = ("total", "weight", "low", "high", "count")

    def __init__(self):
        self.total = 0.0
        self.weight = 0.0
        self.low: float | None = None
        self.high: float | None = None
        self.count = 0

    def add(self, value: float | None, weight: float = 1.0) -> None:
        if value is None:
            return
        value = float(value)
        self.total += value * weight
        self.weight += weight
        self.low = value if self.low is None else min(self.low, value)
        self.high = value if self.high is None else max(self.high, value)
        self.count += 1

    @property
    def mean(self) -> float | None:
        return self.total / self.weight if self.weight > 0 else None

    def merge(self, other: "Stat") -> None:
        self.total += other.total
        self.weight += other.weight
        self.count += other.count
        for attr, pick in (("low", min), ("high", max)):
            a, b = getattr(self, attr), getattr(other, attr)
            setattr(self, attr, b if a is None else (a if b is None else pick(a, b)))


METRICS = ("program_islemci", "program_cekirdek", "sistem_islemci", "program_bellek", "sistem_bellek",
           "gpu_kullanim", "gpu_bellek", "gpu_sicaklik", "program_gpu", "program_gpu_bellek", "oyun_gpu",
           "oyun_gpu_bellek", "fps",
           # yakalama yardımcı süreci (WGC) ve programla toplamı (yalnızca yardımcı süreç çalışırken ölçülür)
           "yardimci_islemci", "yardimci_cekirdek", "yardimci_bellek", "yardimci_gpu", "yardimci_gpu_bellek",
           "toplam_islemci", "toplam_bellek")


MODE_TITLES = {"online": "Çevrim içi (internet)", "offline": "Çevrim dışı (bilgisayarda)",
               "fast": "Hızlı (önce bilgisayar, sonra internet)"}
MODE_SHORT = {"online": "Çevrim içi", "offline": "Çevrim dışı", "fast": "Hızlı"}


class Segment:
    """Aynı durumda (çeviri kipi + açık özellikler) geçen sürenin ölçümleri."""

    def __init__(self, key: tuple, started_wall: float):
        self.key = key
        self.seconds = 0.0
        self.first_wall = started_wall
        self.last_wall = started_wall
        self.stats = {name: Stat() for name in METRICS}
        self.counters: collections.Counter = collections.Counter()
        self.foreground: collections.Counter = collections.Counter()
        self.gpu_others: collections.Counter = collections.Counter()    # program adı → (% × saniye)

    @property
    def mode(self) -> str:
        return self.key[0]

    @property
    def active(self) -> bool:
        return bool(self.key[1])

    def title(self) -> str:
        mode = MODE_TITLES.get(self.key[0], MODE_TITLES["online"])
        what = "canlı ekran çevirisi açık" if self.key[1] else "canlı çeviri kapalı (boşta)"
        return f"{mode} · {what}"

    def merge(self, other: "Segment") -> None:
        self.seconds += other.seconds
        self.first_wall = min(self.first_wall, other.first_wall)
        self.last_wall = max(self.last_wall, other.last_wall)
        for name in METRICS:
            self.stats[name].merge(other.stats[name])
        self.counters.update(other.counters)
        self.foreground.update(other.foreground)
        self.gpu_others.update(other.gpu_others)


def flatten_counters(translator: dict | None, screen: dict | None) -> dict[str, float]:
    """Çevirmenin ve ekran okumanın birikimli sayaçları, tek düz sözlük (bölümlere farkları eklenir)."""
    out: dict[str, float] = {}
    for name, st in ((translator or {}).get("motorlar") or {}).items():
        out[f"ceviri.{name}.istek"] = float(st.get("istek", 0))
        out[f"ceviri.{name}.ms"] = float(st.get("ms", 0.0))
        out[f"ceviri.{name}.hata"] = float(st.get("hata", 0))
    for name, value in ((translator or {}).get("sayaclar") or {}).items():
        out[f"ceviri.{name}"] = float(value)
    out["ceviri.yinelenen"] = float((translator or {}).get("yinelenen", 0) or 0)
    for name, value in ((translator or {}).get("baglanti") or {}).items():
        out[f"ceviri.bağlantı {name}"] = float(value or 0)
    for name, value in ((translator or {}).get("yedek_baglanti") or {}).items():   # yedek hizmet: Microsoft
        out[f"ceviri.yedek bağlantı {name}"] = float(value or 0)
    for key in ("şerit", "tüm ekran", "okuma ms", "model satır", "model ms", "model önbellek", "konan şerit",
                "şerit gecikmesi ms", "bakış", "çeviri isteği", "çeviri ms", "durulmuş okuma", "zorla okuma",
                "ikinci okuma", "tutulan şerit", "düzeltilen okunuş", "değişen sayı",
                "hızlı çeviri", "hızlı çeviri ms", "hızlı şerit", "hızlı şerit gecikmesi ms", "düzeltme gelen",
                "düzeltme gecikmesi ms", "hızlı: düzeltilen", "hızlı: aynı kalan", "hızlı: kalkan şerit",
                "hızlı: düzeltme gelmedi",
                # okunuş kuralları (bkz. _segment_lines: "Okunuş kuralları")
                "model uzatma", "model birleşen parça", "sözlük kararı", "bekletilen okunuş", "gereksiz düzeltme",
                "bekleyenin yerine geçen okunuş", "dönüş beklemesi",
                # satır bulucu (bkz. _segment_lines: "Satır bulucu")
                "bulucu pencere", "bulucu ms", "bulucu önbellek", "bulunan satır", "bulunan eksik satır",
                "bulunan yer", "ölçülen yazı boyu", "yeri güvenilmez okunuş",
                # iki okunuşun sözcük sözcük birleştirilmesi, sona yapışan yankı
                "sözcüğü Windows'tan", "birleşen okunuş", "atılan yankı",
                # kırıntı ve noktalama kuralları
                "atılan kırıntı", "bozuk yankı", "düzeltilen noktalama", "oynayan kutu",
                # kutunun altında kalan yazının görünen başı, ortası okunamayan satır
                "kapanan yazının başı", "delikli satır",
                # Windows okuyucusunun eğik bulduğu görüntü (bkz. egiklik.py)
                "eğik sanılan okuma", "eğik okuma",
                # programın kendi bulduğu oyun adları (bkz. ad_bul.py)
                "bulunan ad"):
        out[f"ekran.{key}"] = float((screen or {}).get(key, 0) or 0)
    return out


class PerfMonitor(threading.Thread):
    """Arka planda ölçer, bölümlere toplar, raporu yazar."""

    def __init__(self, context, translator=None, screen=None, frames=None, path: Path | str | None = None,
                 interval: float = 2.0, header=None, system: SystemSampler | None = None,
                 gpu: GpuSampler | None = None, clock=time.monotonic, wall=time.time, helper=None):
        super().__init__(name="performans", daemon=True)
        self.context = context            # () → {"kip": "online"|"offline"|"fast", "ekran": bool}
        self.translator = translator      # () → Translator.perf_snapshot()
        self.screen = screen              # () → ScreenWorker.perf_snapshot()
        self.frames = frames              # () → (toplam kare, toplam yakalama) ya da None
        self.helper = helper              # () → yakalama yardımcı sürecinin (WGC) kimliği; yoksa 0
        self.header = header              # () → raporun başına yazılacak satırlar
        self.path = Path(path) if path else None
        self.interval = float(interval)
        # Ölçücüler ilk ölçümde, ölçüm iş parçacığında kurulur: Windows sayaçlarının (PDH) ve NVIDIA kitaplığının
        # açılması bozuk sayaçlı bilgisayarlarda saniyeler sürebilir; programın açılışını bekletmesin
        self.system = system
        self.gpu = gpu
        self.clock, self.wall = clock, wall
        self.cores = max(1, os.cpu_count() or 1)
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self.segments: dict[tuple, Segment] = {}
        self.order: list[tuple] = []
        self._proc_names: dict[int, str] = {}      # pid → program adı (bkz. _other_gpu_users)
        self.started_wall = wall()
        self._prev: dict | None = None
        self._written = 0.0
        self._listeners: list = []                 # her ölçümde çağrılanlar (bkz. add_listener)

    # --- ölçüm ----------------------------------------------------------------------------------
    def _samplers(self) -> None:
        if self.system is None:
            self.system = SystemSampler()
        if self.gpu is None:
            self.gpu = GpuSampler()

    def add_listener(self, fn) -> None:
        """Her ölçümde fn(duvar saati, değerler, öteki GPU kullanıcıları, süre) çağrılır (FPS deneyi adım adım
        ekran kartı paylarını buradan alır). Ölçüm iş parçacığında çağrılır: çabuk dönmeli."""
        with self._lock:
            if fn not in self._listeners:
                self._listeners.append(fn)

    def remove_listener(self, fn) -> None:
        with self._lock:
            if fn in self._listeners:
                self._listeners.remove(fn)

    def _read(self) -> dict:
        self._samplers()
        now = self.clock()
        snap: dict = {"t": now, "cpu": self.system.process_cpu_seconds(), "sys": self.system.system_cpu_times()}
        for name, source in (("ceviri", self.translator), ("ekran", self.screen), ("kare", self.frames)):
            try:
                snap[name] = source() if source is not None else None
            except Exception:
                log.debug("Performans kaynağı okunamadı: %s", name, exc_info=True)
                snap[name] = None
        # sayaçlar hemen düz sayılara çevrilir: kaynak aynı sözlüğü yerinde değiştirse de fark doğru çıkar
        snap["sayac"] = flatten_counters(snap.pop("ceviri"), snap.pop("ekran"))
        snap["yardimci"] = self._helper_usage()
        return snap

    def _helper_usage(self) -> tuple[int, float, int] | None:
        """(süreç kimliği, işlemci süresi sn, bellek bayt): yakalama yardımcı süreci çalışıyorsa; yoksa None."""
        if self.helper is None:
            return None
        try:
            pid = int(self.helper() or 0)
            usage = getattr(self.system, "process_usage", None)
            got = usage(pid) if pid and callable(usage) else None
            return (pid, float(got[0]), int(got[1])) if got else None
        except Exception:
            log.debug("Yardımcı süreç ölçülemedi", exc_info=True)
            return None

    def sample_once(self) -> None:
        """Bir ölçüm alır ve bir önceki ölçümden bu yana geçen süreyi o anki bölüme ekler."""
        snap = self._read()
        try:
            ctx = dict(self.context() or {})
        except Exception:
            ctx = {}
        key = (ctx.get("kip") if ctx.get("kip") in ("offline", "fast") else "online", bool(ctx.get("ekran")))
        snap["canli"] = key[1]
        prev, self._prev = self._prev, snap
        if prev is None:
            return
        dt = snap["t"] - prev["t"]
        if dt <= 0.2 or dt > 30.0:        # (bilgisayar uyudu ya da ölçüm üst üste geldi: bu aralık sayılmaz)
            return
        values: dict[str, float | None] = dict.fromkeys(METRICS)
        cpu = max(0.0, snap["cpu"] - prev["cpu"]) / dt * 100.0
        values["program_cekirdek"] = cpu                       # tek çekirdeğin yüzdesi
        values["program_islemci"] = cpu / self.cores           # bütün işlemcinin yüzdesi
        if snap["sys"] and prev["sys"]:
            total = snap["sys"][1] - prev["sys"][1]
            idle = snap["sys"][0] - prev["sys"][0]
            if total > 0:
                values["sistem_islemci"] = max(0.0, min(100.0, (1.0 - idle / total) * 100.0))
        mem = self.system.process_memory()
        if mem:
            values["program_bellek"] = mem[0] / 1048576.0
        sysmem = self.system.system_memory()
        if sysmem and sysmem[0]:
            values["sistem_bellek"] = (1.0 - sysmem[1] / sysmem[0]) * 100.0
        gpu = self.gpu.totals() or {}
        values["gpu_kullanim"] = gpu.get("kullanim")
        values["gpu_bellek"] = gpu.get("bellek")
        values["gpu_sicaklik"] = gpu.get("sicaklik")
        helper, helper_before = snap.get("yardimci"), prev.get("yardimci")
        if helper:
            if helper[2] > 0:
                values["yardimci_bellek"] = helper[2] / 1048576.0
                if values["program_bellek"] is not None:
                    values["toplam_bellek"] = values["program_bellek"] + values["yardimci_bellek"]
            if helper_before and helper_before[0] == helper[0] and helper[1] >= helper_before[1]:
                # (aynı süreç: kimliği değiştiyse yeniden açılmıştır, süresi baştan sayılır)
                used = (helper[1] - helper_before[1]) / dt * 100.0
                values["yardimci_cekirdek"] = used
                values["yardimci_islemci"] = used / self.cores
                values["toplam_islemci"] = (cpu + used) / self.cores
        fg = self.system.foreground()
        me = os.getpid()
        pids = [me] + ([fg[0]] if fg and fg[0] != me else [])
        if helper and helper[0] not in pids:
            pids.append(helper[0])                # (ekran kartı payı da; "öteki programlar" arasında sayılmasın)
        per = self.gpu.per_process(pids)
        if me in per:
            values["program_gpu"] = per[me]["kullanim"]
            values["program_gpu_bellek"] = per[me]["bellek"]
        if helper and helper[0] in per:
            values["yardimci_gpu"] = per[helper[0]]["kullanim"]
            values["yardimci_gpu_bellek"] = per[helper[0]]["bellek"]
        if fg and fg[0] in per and fg[0] != me:
            values["oyun_gpu"] = per[fg[0]]["kullanim"]
            values["oyun_gpu_bellek"] = per[fg[0]]["bellek"]
        others = self._other_gpu_users(pids)
        if snap["kare"] and prev["kare"] and snap["canli"] and prev.get("canli"):
            # (Yalnızca canlı ekran çevirisi aralığın başında da sonunda da açıksa: açılıp kapanırken ya da tek
            # seferlik "ekranı çevir"de birkaç yakalama olur, onlardan "10 FPS" gibi anlamsız bir sayı çıkıyordu.)
            frames = snap["kare"][0] - prev["kare"][0]
            grabs = snap["kare"][1] - prev["kare"][1]
            if grabs >= 3 and frames >= 0:     # yakalama bu aralık boyunca çalıştıysa
                values["fps"] = frames / dt
        with self._lock:
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn(self.wall(), dict(values), dict(others), dt)
            except Exception:
                log.debug("Performans dinleyicisi hata verdi", exc_info=True)
        if ctx.get("deney"):
            # FPS deneyi sürüyor: program o sırada kendi kendine ekran yakalayıp pencere açıp kapatıyor. Bu ölçümler
            # olağan kullanımı göstermez; rapordaki bölümlere karışmasın (deney kendi dökümünü günlüğe yazar).
            return
        deltas = {}
        now_c, old_c = snap["sayac"], prev["sayac"]
        for name, value in now_c.items():
            diff = value - old_c.get(name, 0.0)
            if diff > 0:
                deltas[name] = diff
        with self._lock:
            seg = self.segments.get(key)
            if seg is None:
                seg = self.segments[key] = Segment(key, self.wall() - dt)
                self.order.append(key)
            seg.seconds += dt
            seg.last_wall = self.wall()
            for name, value in values.items():
                seg.stats[name].add(value, dt)
            seg.counters.update(deltas)
            if fg and fg[1] and fg[0] != me:
                seg.foreground[fg[1]] += dt
            for name, used in others.items():
                seg.gpu_others[name] += used * dt

    def _other_gpu_users(self, pids) -> dict[str, float]:
        """Oyun ve bu program DIŞINDA ekran kartını kullananlar (program adı → %). Ekran kartı
        doluyken kalan payı kimin kullandığı (örneğin Windows'un pencere birleştiricisi dwm.exe) raporda görülsün."""
        try:
            engines = getattr(self.gpu, "other_engines", None)
            used = engines(pids) if callable(engines) else {
                pid: (value, "") for pid, value in self.gpu.other_processes(pids).items()}
        except Exception:  # noqa: BLE001 — ek bilgi; ölçümü durdurmamalı
            return {}
        if not used:
            return {}
        if any(pid not in self._proc_names for pid in used):
            names = self.system.process_names()
            if names:
                self._proc_names = names
        out: dict[str, float] = collections.defaultdict(float)
        for pid, (value, engine) in used.items():
            name = self._proc_names.get(pid) or "adı alınamayan süreç"
            # (3D olağan olan: yazılmaz. Öteki motorlar adıyla: "nvcontainer.exe [VideoEncode]")
            out[name if engine in ("", "3D") else f"{name} [{engine}]"] += value
        return dict(out)

    def run(self) -> None:
        while not self._stop_event.wait(self.interval):
            try:
                self.sample_once()
                if self.path is not None and self.clock() - self._written >= 60.0:
                    self.write_report()
            except Exception:
                log.debug("Performans ölçümü hata verdi", exc_info=True)

    def stop(self) -> None:
        """Ölçümü durdurur (hiç başlatılmadıysa da çağrılabilir) ve raporu son kez yazar."""
        self._stop_event.set()
        try:
            if self.path is not None and self.segments:
                self.write_report()
        except Exception:
            log.debug("Performans raporu yazılamadı", exc_info=True)

    def reset(self) -> None:
        """Ölçümleri sıfırlar (yeni bir deneme için)."""
        with self._lock:
            self.segments.clear()
            self.order.clear()
            self.started_wall = self.wall()

    # --- rapor ----------------------------------------------------------------------------------
    def summary(self) -> str:
        """Ayarlar penceresi için tek satır."""
        with self._lock:
            total = sum(s.seconds for s in self.segments.values())
            active = [s for s in self.segments.values() if s.active]
        if not total:
            return "henüz ölçüm yok"
        parts = [f"{_duration(total)} ölçüldü"]
        for mode, label in (("online", "çevrim içi"), ("offline", "çevrim dışı"), ("fast", "hızlı")):
            secs = sum(s.seconds for s in active if s.mode == mode)
            if secs:
                parts.append(f"{label} {_duration(secs)}")
        return " · ".join(parts)

    def _engine_line(self, c: collections.Counter) -> str:
        names = {"google": "Google", "microsoft": "Microsoft (yedek)", "deepl": "DeepL", "ollama": "Ollama",
                 "local": "Çevrim dışı model"}
        parts = []
        for eng in ("google", "microsoft", "deepl", "ollama", "local"):
            n = c.get(f"ceviri.{eng}.istek", 0)
            err = c.get(f"ceviri.{eng}.hata", 0)
            if n or err:
                text = f"{names[eng]}: {int(n)} çeviri"
                if n:
                    text += f", ortalama {_n(c.get(f'ceviri.{eng}.ms', 0.0) / n)} ms"
                if err:
                    text += f", {int(err)} başarısız"
                parts.append(text)
        if not parts:
            parts.append("yeni çeviri yapılmadı")
        extra = []
        if c.get("ceviri.önbellek"):
            extra.append(f"{int(c['ceviri.önbellek'])} önbellekten")
        if c.get("ceviri.sınır"):
            # Google'ın ücretsiz adresi bu bağlantıdan gelen istekleri sınırladı: internet çalışıyordur
            text = f"Google {int(c['ceviri.sınır'])} isteği \"çok fazla istek\" diye reddetti (HTTP 429)"
            if c.get("ceviri.sınırda gönderilmeyen"):
                text += f", sınır sürerken {int(c['ceviri.sınırda gönderilmeyen'])} istek hiç gönderilmedi"
            extra.append(text)
        if c.get("ceviri.yedek sınır"):
            # yedek hizmet de istekleri reddetti: o sırada çevrim dışı model çevirir
            extra.append(f"Microsoft {int(c['ceviri.yedek sınır'])} isteği reddetti (HTTP 429/403)")
        if c.get("ceviri.yarış"):
            # Google geciktiği için (ya da o sırada genel olarak yavaş olduğu için) aynı yazı Microsoft'a da
            # soruldu; hangisi önce geldiyse o gösterildi
            text = (f"Google geciktiği için {int(c['ceviri.yarış'])} yazı Microsoft'a da soruldu: "
                    f"{int(c.get('ceviri.yarışı yedek kazandı', 0))} tanesinde Microsoft, "
                    f"{int(c.get('ceviri.yarışı Google kazandı', 0))} tanesinde Google önce geldi")
            notes = []
            if c.get("ceviri.yarış: beklemeden"):
                notes.append(f"{int(c['ceviri.yarış: beklemeden'])} tanesi Google yavaş olduğu için beklemeden")
            if c.get("ceviri.yarış yedek yanıt"):
                notes.append("Microsoft'un kendi yanıtı ortalama "
                             f"{_n(c.get('ceviri.yarış yedek ms', 0.0) / c['ceviri.yarış yedek yanıt'])} ms")
            if c.get("ceviri.yarış google geç"):
                notes.append("Google'ın geç gelen yanıtı ortalama "
                             f"{_n(c.get('ceviri.yarış google geç ms', 0.0) / c['ceviri.yarış google geç'])} ms")
            if c.get("ceviri.yarış yedek hata"):
                notes.append(f"Microsoft {int(c['ceviri.yarış yedek hata'])} kez yanıt veremedi")
            if notes:
                text += " (" + "; ".join(notes) + ")"
            extra.append(text)
        if c.get("ceviri.yerele düşen"):
            extra.append(f"{int(c['ceviri.yerele düşen'])} kez çevrim içi çeviri alınamadığı için çevrim dışı modele "
                         "düşüldü")
        if c.get("ceviri.çevrim içine düşen"):
            extra.append(f"{int(c['ceviri.çevrim içine düşen'])} kez çevrim dışı model çeviremediği için "
                         "internete gidildi")
        if c.get("ceviri.yinelenen"):
            extra.append(f"{int(c['ceviri.yinelenen'])} yavaş istek yinelendi")
        if c.get("ceviri.cümlelere bölünen"):
            # birkaç cümlelik yazının cümleleri ayrı ayrı, aynı anda istenir (bkz. Translator._google_sentences)
            extra.append(f"{int(c['ceviri.cümlelere bölünen'])} yazı cümle cümle istendi "
                         f"({int(c.get('ceviri.cümle isteği', 0))} cümle Google'dan, "
                         f"{int(c.get('ceviri.cümle bellekten', 0))} cümle bellekten)")
        if c.get("ceviri.bağlantı yeni") or c.get("ceviri.bağlantı acik"):
            # (ısıtma istekleri dahil) açık bağlantıdan giden istek hızlıdır; her yeni bağlantı bir el sıkışmadır
            text = (f"Google bağlantısı: {int(c.get('ceviri.bağlantı acik', 0))} istek açık bağlantıdan, "
                    f"{int(c.get('ceviri.bağlantı yeni', 0))} yeni bağlantı")
            if c.get("ceviri.bağlantı kopuk"):
                text += f", {int(c['ceviri.bağlantı kopuk'])} kopuk çıktı"
            if c.get("ceviri.ısıtma isteği"):
                text += f"; bunların {int(c['ceviri.ısıtma isteği'])} tanesi bağlantıyı sıcak tutan boş istek"
            extra.append(text)
        if c.get("ceviri.yedek bağlantı yeni") or c.get("ceviri.yedek bağlantı acik"):
            text = (f"Microsoft bağlantısı: {int(c.get('ceviri.yedek bağlantı acik', 0))} istek açık bağlantıdan, "
                    f"{int(c.get('ceviri.yedek bağlantı yeni', 0))} yeni bağlantı")
            if c.get("ceviri.yedek bağlantı kopuk"):
                text += f", {int(c['ceviri.yedek bağlantı kopuk'])} kopuk çıktı"
            if c.get("ceviri.yedek bağlantı hazırlığı"):
                text += (f"; {int(c['ceviri.yedek bağlantı hazırlığı'])} bağlantı yazı gelmeden önce hazırlandı "
                         "(istek gönderilmeden)")
            extra.append(text)
        if c.get("ceviri.sözlük"):
            extra.append(f"{int(c['ceviri.sözlük'])} düğme/menü yazısı yerleşik sözlükten")
        if c.get("ceviri.yeniden istenen"):
            extra.append(f"{int(c['ceviri.yeniden istenen'])} cümle çevrilmeden geldiği için yeniden istendi "
                         f"({int(c.get('ceviri.yeniden çevrilen', 0))} tanesi çevrildi)")
        if c.get("ceviri.yerel parti"):
            extra.append(f"çevrim dışı model {int(c.get('ceviri.yerel istek', 0))} isteği "
                         f"{int(c['ceviri.yerel parti'])} partide çevirdi")
        if c.get("ceviri.yerel cümle bellekten"):
            extra.append(f"{int(c['ceviri.yerel cümle bellekten'])} cümle bellekten "
                         f"({int(c.get('ceviri.yerel cümle', 0))} cümle çevrildi)")
        return "; ".join(parts) + ("; " + "; ".join(extra) if extra else "")

    @staticmethod
    def _length_line(c: collections.Counter) -> str:
        """Google isteklerinin süresi, yazının uzunluğuna göre: süre uzunlukla artıyor mu, cümle cümle
        istemek kazandırıyor mu, buradan görülür. Yazıların kendisi yazılmaz."""
        parts = []
        for label in ("1-25", "26-60", "61-120", "121+"):
            n = c.get(f"ceviri.uzunluk {label} istek", 0)
            if n:
                parts.append(f"{label} harf: {int(n)} istek, ortalama "
                             f"{_n(c.get(f'ceviri.uzunluk {label} ms', 0.0) / n)} ms")
        if not parts:
            return ""
        text = "Google isteklerinin süresi (yazının uzunluğuna göre) — " + " · ".join(parts)
        n = c.get("ceviri.cümleli yazı", 0)
        if n:
            text += (f"; cümle cümle istenen {int(n)} yazı: ortalama {_n(c.get('ceviri.cümleli yazı harf', 0.0) / n)} "
                     f"harf, {_n(c.get('ceviri.cümleli yazı ms', 0.0) / n)} ms")
        return text

    def _segment_lines(self, seg: Segment) -> list[str]:
        s, c = seg.stats, seg.counters
        t0 = time.strftime("%H:%M:%S", time.localtime(seg.first_wall))
        t1 = time.strftime("%H:%M:%S", time.localtime(seg.last_wall))
        lines = [f"  Süre: {_duration(seg.seconds)} ({t0} – {t1})"]
        if seg.foreground:
            top = seg.foreground.most_common(2)
            lines.append("  Öndeki program: " + ", ".join(
                f"{name} (%{int(100 * secs / max(1.0, seg.seconds))})" for name, secs in top))
        lines.append(f"  Program — işlemci: ortalama %{_n(s['program_islemci'].mean, 1)} (en çok "
                     f"%{_n(s['program_islemci'].high, 1)}; tek çekirdeğe göre %{_n(s['program_cekirdek'].mean)}) · "
                     f"bellek: {_n(s['program_bellek'].mean)} MB")
        if s["yardimci_islemci"].count or s["yardimci_bellek"].count:
            text = (f"  Yakalama yardımcı süreci (WGC) — işlemci: ortalama %{_n(s['yardimci_islemci'].mean, 1)} (en çok "
                    f"%{_n(s['yardimci_islemci'].high, 1)}; tek çekirdeğe göre %{_n(s['yardimci_cekirdek'].mean)}) · "
                    f"bellek: {_n(s['yardimci_bellek'].mean)} MB")
            if s["yardimci_gpu"].count:
                text += (f" · ekran kartı: %{_n(s['yardimci_gpu'].mean, 1)}, "
                         f"{_n(s['yardimci_gpu_bellek'].mean)} MB")
            lines.append(text)
            lines.append(f"  Program + yardımcı süreç (yardımcı süreç çalışırken) — işlemci: ortalama "
                         f"%{_n(s['toplam_islemci'].mean, 1)} (en çok %{_n(s['toplam_islemci'].high, 1)}) · "
                         f"bellek: {_n(s['toplam_bellek'].mean)} MB")
        lines.append(f"  Bilgisayar — işlemci: ortalama %{_n(s['sistem_islemci'].mean)} (en çok "
                     f"%{_n(s['sistem_islemci'].high)}) · bellek: %{_n(s['sistem_bellek'].mean)} dolu")
        lines.append(f"  Ekran kartı — kullanım: ortalama %{_n(s['gpu_kullanim'].mean)} (en çok "
                     f"%{_n(s['gpu_kullanim'].high)}) · bellek: {_n(s['gpu_bellek'].mean)} MB · sıcaklık: "
                     f"{_n(s['gpu_sicaklik'].mean)} °C")
        lines.append(f"  Ekran kartından programın payı: kullanım %{_n(s['program_gpu'].mean, 1)} (en çok "
                     f"%{_n(s['program_gpu'].high, 1)}) · bellek {_n(s['program_gpu_bellek'].mean)} MB; öndeki "
                     f"programın (oyunun): %{_n(s['oyun_gpu'].mean)} · {_n(s['oyun_gpu_bellek'].mean)} MB")
        others = [(name, total / max(1.0, seg.seconds)) for name, total in seg.gpu_others.most_common(5)]
        others = [(name, mean) for name, mean in others if mean >= 1.0]
        if others:
            lines.append("  Ekran kartını kullanan öteki programlar: "
                         + " · ".join(f"{name} %{_n(mean)}" for name, mean in others))
        if s["fps"].count:
            lines.append(f"  Ekrana gelen kare/sn (oyunun FPS sayacı DEĞİL): ortalama {_n(s['fps'].mean)}, en düşük "
                         f"{_n(s['fps'].low)}, en yüksek {_n(s['fps'].high)}")
        else:
            lines.append("  Ekrana gelen kare: ölçülemedi (yalnızca canlı ekran çevirisi açıkken ve hızlı yakalama "
                         "(DXGI) çalışırken ölçülür)")
        lines.append("  Çeviri — " + self._engine_line(c))
        by_length = self._length_line(c)
        if by_length:
            lines.append("  " + by_length)
        reads = c.get("ekran.şerit", 0) + c.get("ekran.tüm ekran", 0)
        if reads:
            text = (f"  Ekran okuma — {int(reads)} okuma (dakikada {_n(reads / max(1.0, seg.seconds) * 60)}), "
                    f"ortalama {_n(c.get('ekran.okuma ms', 0.0) / reads)} ms")
            rows = c.get("ekran.model satır", 0)
            if rows:
                text += f"; satır okuyucu {int(rows)} satır, ortalama {_n(c.get('ekran.model ms', 0.0) / rows)} ms"
            placed = c.get("ekran.konan şerit", 0)
            if placed:
                text += f"; okumadan şeride ortalama {_n(c.get('ekran.şerit gecikmesi ms', 0.0) / placed)} ms"
            lines.append(text)
            calm, forced = c.get("ekran.durulmuş okuma", 0), c.get("ekran.zorla okuma", 0)
            second = c.get("ekran.ikinci okuma", 0)
            if calm or forced or second:
                lines.append(f"  Okuyucu — {int(calm)} okuma yazı durulunca, {int(forced)} okuma süre dolunca; "
                             f"{int(second)} ikinci (beyaz yazı) okuma")
            held, looks = c.get("ekran.tutulan şerit", 0), c.get("ekran.bakış", 0)
            fixed, renum = c.get("ekran.düzeltilen okunuş", 0), c.get("ekran.değişen sayı", 0)
            if held or fixed or renum:
                # (her bakışta, yazısı yerinde durduğu için yeniden okunmayan şerit sayısı toplanır)
                lines.append(f"  Duran yazı — bakış başına ortalama {_n(held / max(1.0, looks), 1)} şerit yeniden "
                             f"okunmadan tutuldu; {int(fixed)} bozuk ilk okunuş düzeltildi, {int(renum)} sayı güncellendi")
        searched, found = c.get("ekran.bulucu pencere", 0), c.get("ekran.bulunan satır", 0)
        if searched or found:
            # Windows'un parça parça, eksik ya da yanlış yerde verdiği satırlar yazı bulucu modelle bulunur
            lines.append(f"  Satır bulucu — şüpheli yazı {int(searched)} kez arandı (ortalama "
                         f"{_n(c.get('ekran.bulucu ms', 0.0) / max(1.0, searched))} ms; "
                         f"{int(c.get('ekran.bulucu önbellek', 0))} kez yazı değişmediği için aranmadı); "
                         f"{int(found)} satır bulunan yerinden okundu: bunların "
                         f"{int(c.get('ekran.bulunan eksik satır', 0))} tanesi Windows'un hiç görmediği satır, "
                         f"{int(c.get('ekran.bulunan yer', 0))} tanesi kutusu yanlış yerde gelen satır; "
                         f"{int(c.get('ekran.ölçülen yazı boyu', 0))} satırın yazı boyu görüntüden ölçüldü")
        rules = [(int(c.get("ekran." + key, 0)), text) for key, text in (
            ("model uzatma", "satırın gerisi satır okuyucudan alındı"),
            ("model birleşen parça", "üst üste binen satır parçası birleştirildi"),
            ("sözlük kararı", "kez iki okunuş arasında sözcük listesi karar verdi"),
            ("bekletilen okunuş", "farklı okunuş bir kez daha gelmesi için bekletildi"),
            ("bekleyenin yerine geçen okunuş", "kez çevirisi beklenen bozuk okunuşun yerine düzgünü geçti"),
            ("gereksiz düzeltme", "kez çeviriyi değiştirmeyecek düzeltme uygulanmadı"),
            ("dönüş beklemesi", "kez oyuna dönüşte ilk okumadan önce beklendi"),
            ("yeri güvenilmez okunuş", "kez kutusu şişkin gelen okunuş duran şeridi yerinden oynatmadı"),
            ("sözcüğü Windows'tan", "satırda modelin bozduğu sözcük Windows'un okunuşundan alındı"),
            ("birleşen okunuş", "kez yeni okunuş gösterilenle sözcük sözcük birleştirildi"),
            ("atılan yankı", "kez öbeğin sonuna yapışan yinelenmiş parça atıldı"),
            ("atılan kırıntı", "kırıntı (sahnedeki desen ya da satırın bozuk okunmuş parçası) çevrilmedi"),
            ("bozuk yankı", "kez duran yazının bozuk okunmuş parçası şeridin yerine geçmedi"),
            ("düzeltilen noktalama", "okunuşta yersiz nokta ya da çift im düzeltildi"),
            ("oynayan kutu", "kez kutusu az oynayan aynı okunuş şeridi yerinden oynatmadı"),
            ("kapanan yazının başı", "kez bir kutunun altında kalan yazının görünen yarısı çevrilmedi"),
            ("delikli satır", "kez ortası okunamayan satır çevrilmeden bir daha okundu"),
            ("eğik sanılan okuma", "kez Windows okuyucusu ekranı eğik sandı: kutular düzeltildi, okuma doğrulandı"),
            ("eğik okuma", "kez eğik yazının kutuları yerine çevrildi"),
            ("bulunan ad", "kez program oyunda yeni bir ad buldu (çevrilmeyecek)"))]
        if any(n for n, _text in rules):
            lines.append("  Okunuş kuralları — " + "; ".join(f"{n} {text}" for n, text in rules if n))
        quick = c.get("ekran.hızlı şerit", 0)
        came = c.get("ekran.düzeltme gelen", 0)
        if quick or came:
            text = (f"  Hızlı kip — {int(quick)} yeni yazının şeridi önce bilgisayardaki modelin çevirisiyle kondu "
                    f"(okumadan ortalama {_n(c.get('ekran.hızlı şerit gecikmesi ms', 0.0) / max(1.0, quick))} ms sonra)")
            if came:
                text += (f"; çevrim içi çeviri okumadan ortalama "
                         f"{_n(c.get('ekran.düzeltme gecikmesi ms', 0.0) / came)} ms sonra geldi: "
                         f"{int(c.get('ekran.hızlı: düzeltilen', 0))} şeridin çevirisi değişti, "
                         f"{int(c.get('ekran.hızlı: aynı kalan', 0))} aynı kaldı")
            gone, missed = c.get("ekran.hızlı: kalkan şerit", 0), c.get("ekran.hızlı: düzeltme gelmedi", 0)
            if gone:
                text += f", {int(gone)} şerit kalktı (çevrilecek bir şey yokmuş)"
            if missed:
                text += f"; {int(missed)} kez çevrim içi çeviri gelmedi (modelinki kaldı)"
            lines.append(text)
        return lines

    def _compare_lines(self, segments: list[Segment]) -> list[str]:
        """Kipleri (çevrim içi, çevrim dışı, hızlı) yan yana koyar (canlı çevirinin açık olduğu bölümler)."""
        merged: dict[str, Segment] = {}
        for seg in segments:
            if not seg.active:
                continue
            if seg.mode not in merged:
                merged[seg.mode] = Segment((seg.mode, True, False), seg.first_wall)
            merged[seg.mode].merge(seg)
        order = [m for m in ("online", "offline", "fast") if m in merged]
        if len(order) < 2:
            missing = "çevrim dışı" if order == ["online"] else "çevrim içi"
            return [f"  Karşılaştırma için {missing} kipte de canlı çeviriyi bir süre çalıştırın." if merged else
                    "  Karşılaştırma için canlı çeviriyi iki kipte de bir süre çalıştırın."]

        def tr_ms(seg: Segment) -> float | None:
            c = seg.counters
            if seg.mode == "fast" and c.get("ekran.hızlı çeviri", 0):
                # hızlı kipte şeridi getiren, modelin çevirisidir (çevrim içi çeviri ardından gelir)
                return c.get("ekran.hızlı çeviri ms", 0.0) / c["ekran.hızlı çeviri"]
            engines = ("local",) if seg.mode == "offline" else ("google", "microsoft", "deepl", "ollama")
            n = sum(c.get(f"ceviri.{e}.istek", 0) for e in engines)
            return sum(c.get(f"ceviri.{e}.ms", 0.0) for e in engines) / n if n else None

        def strip_ms(seg: Segment) -> float | None:
            n = seg.counters.get("ekran.konan şerit", 0)
            return seg.counters.get("ekran.şerit gecikmesi ms", 0.0) / n if n else None

        def row(name: str, cell) -> tuple:
            return (name,) + tuple(cell(merged[m]) for m in order)

        rows = [
            row("Süre", lambda g: _duration(g.seconds)),
            row("Çeviri süresi (ortalama)", lambda g: _n(tr_ms(g), 0, " ms")),
            row("Okumadan şeride (ortalama)", lambda g: _n(strip_ms(g), 0, " ms")),
            row("Ekrana gelen kare/sn (ortalama)", lambda g: _n(g.stats["fps"].mean)),
            row("Ekrana gelen kare/sn (en düşük)", lambda g: _n(g.stats["fps"].low)),
            row("Program işlemci (ortalama)", lambda g: "%" + _n(g.stats["program_islemci"].mean, 1)),
            row("Program bellek", lambda g: _n(g.stats["program_bellek"].mean, 0, " MB")),
            row("Yardımcı süreç işlemci (WGC)", lambda g: "%" + _n(g.stats["yardimci_islemci"].mean, 1)),
            row("Yardımcı süreç bellek (WGC)", lambda g: _n(g.stats["yardimci_bellek"].mean, 0, " MB")),
            row("Ekran kartı kullanımı (toplam)", lambda g: "%" + _n(g.stats["gpu_kullanim"].mean)),
            row("Ekran kartından programın payı", lambda g: "%" + _n(g.stats["program_gpu"].mean, 1)),
            row("Programın ekran kartı belleği", lambda g: _n(g.stats["program_gpu_bellek"].mean, 0, " MB")),
            row("Ekran kartı belleği (toplam)", lambda g: _n(g.stats["gpu_bellek"].mean, 0, " MB")),
        ]
        width = max(len(r[0]) for r in rows) + 2
        lines = [f"  {'':{width}}" + "".join(f"{MODE_SHORT[m]:>14}" for m in order)]
        lines += [f"  {r[0]:{width}}" + "".join(f"{cell:>14}" for cell in r[1:]) for r in rows]
        return lines

    def _sample_lines(self) -> list[str]:
        """Aynı ekran yazısının çevrim içi ve çevrim dışı çevirisi yan yana (çeviri kalitesini karşılaştırmak için)."""
        try:
            samples = list((self.translator() or {}).get("ornekler") or []) if self.translator is not None else []
        except Exception:
            samples = []
        if not samples:
            return ["  Henüz yok: canlı ekran çevirisi açıkken çevrilen oyun yazıları buraya yazılır."]
        names = {"google": "Google", "microsoft": "Microsoft", "deepl": "DeepL", "ollama": "Ollama"}

        def online_of(item: dict):
            for eng in ("google", "microsoft", "deepl", "ollama"):
                if eng in item:
                    return eng
            return None

        samples.reverse()                                   # en yeniler önce
        both = [(t, i) for t, i in samples if "local" in i and online_of(i)]
        only_on = [(t, i) for t, i in samples if "local" not in i and online_of(i)]
        only_off = [(t, i) for t, i in samples if "local" in i and not online_of(i)]
        lines: list[str] = []
        if both:
            lines.append("  İki kipte de çevrilen yazılar:")
            for n, (text, item) in enumerate(both[:12], 1):
                eng = online_of(item)
                lines.append(f"  {n}) {text}")
                lines.append(f"     Çevrim içi ({names[eng]}, {_n(item[eng][1])} ms): {item[eng][0]}")
                lines.append(f"     Çevrim dışı ({_n(item['local'][1])} ms): {item['local'][0]}")
        else:
            lines.append("  Aynı yazı henüz iki kipte de çevrilmedi: karşılaştırma için iki kipte de aynı yerde "
                         "(aynı satıcı ekranı, aynı konuşma) deneyin.")
            # çevrim dışında, internetten çevrilmiş yazı artık bellekten gelir: model onu çevirmez
            lines.append("  Not: Ayarlar > Çeviri > \"Çevrim dışıyken internetten gelmiş çevirileri kullan\" açıkken "
                         "internetten çevrilmiş yazıyı model yeniden çevirmez; iki kipi karşılaştırmak için o kutuyu "
                         "kapatın.")
        for title, rows, pick in (("Yalnız çevrim içi çevrilenler (son 6):", only_on, online_of),
                                  ("Yalnız çevrim dışı çevrilenler (son 6):", only_off, lambda item: "local")):
            if rows:
                lines.append("  " + title)
                for text, item in rows[:6]:
                    eng = pick(item)
                    who = "" if eng in ("local", "google") else f"{names[eng]}, "    # (Google olağan olandır)
                    lines.append(f"  - {text}")
                    lines.append(f"     → {item[eng][0]}  ({who}{_n(item[eng][1])} ms)")
        return lines

    def report_text(self) -> str:
        with self._lock:
            segments = [self.segments[k] for k in self.order]
        bar = "-" * 78
        from . import edition
        lines = [f"{edition.UPPER_NAME} — PERFORMANS RAPORU",
                 f"Oluşturulma: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(self.wall()))} · ölçüm başlangıcı: "
                 f"{time.strftime('%H:%M:%S', time.localtime(self.started_wall))}"]
        try:
            lines += list(self.header() or []) if self.header is not None else []
        except Exception:
            log.debug("Rapor başlığı alınamadı", exc_info=True)
        gpu, system = self.gpu, self.system           # (ilk ölçümden önce yoklar)
        sources = (", ".join(gpu.sources) or "yok") if gpu is not None else "henüz ölçülmedi"
        lines.append(f"İşlemci: {self.cores} mantıksal çekirdek · ekran kartı ölçüm kaynakları: {sources}"
                     + (f" · {gpu.name}" if gpu is not None and gpu.name else ""))
        problems = {**(system.errors if system is not None else {}), **(gpu.errors if gpu is not None else {})}
        if problems:
            lines.append("Alınamayan ölçümler: " + "; ".join(f"{k}: {v}" for k, v in sorted(problems.items())))
        lines.append(bar)
        if not segments:
            lines.append("Henüz ölçüm yok: program birkaç saniye çalıştıktan sonra yeniden deneyin.")
        for i, seg in enumerate(segments, 1):
            lines.append(f"BÖLÜM {i} — {seg.title()}")
            lines += self._segment_lines(seg)
            lines.append("")
        lines.append(bar)
        lines.append("KARŞILAŞTIRMA (canlı çeviri açıkken)")
        lines += self._compare_lines(segments)
        lines.append(bar)
        lines.append("ÖRNEK ÇEVİRİLER (ekrandaki oyun yazıları)")
        lines += self._sample_lines()
        lines.append(bar)
        lines += ["Notlar:",
                  "- Ölçümler 2 saniyede bir alınır; \"en çok\" ve \"en düşük\" bu 2 saniyelik ölçümlerin uç değerleridir.",
                  "- Program işlemci yüzdesi bütün çekirdeklerin toplamına göredir (Görev Yöneticisi'ndeki gibi).",
                  "- \"Yakalama yardımcı süreci\": canlı çeviride ekranı yakalayan ayrı süreç (WGC; Görev Yöneticisi'nde",
                  "  ikinci bir pythonw.exe). İşlemcisi ve belleği programınkine DAHİL DEĞİLDİR: ikisi ayrı ayrı ve",
                  "  birlikte yazılır. Satır yoksa ya da \"ölçülemedi\" yazıyorsa yardımcı süreç çalışmıyordur (eski",
                  "  yakalama yöntemi) ya da ölçülememiştir.",
                  "- \"Ekrana gelen kare/sn\" Windows'un o ekranı saniyede kaç kez yenilediğidir (çeviri şeritleri ve",
                  "  öteki pencereler de sayılır). OYUNUN FPS'İ DEĞİLDİR ve oyunun sayacıyla karşılaştırılamaz",
                  "  (bir denemede burada 123 yazarken oyunun sayacı 45 gösteriyordu). Oyunun FPS'i için oyunun kendi",
                  "  sayacına bakın; program kapalıyken ve açıkken aynı yerde durup not edin.",
                  "- \"Ekran kartını kullanan öteki programlar\": oyun ve bu program dışında ekran kartını en çok",
                  "  kullananlar (dwm.exe = Windows'un pencereleri ekranda birleştiren parçası). Yalnızca program",
                  "  adı yazılır.",
                  "- Yeni bir deneme için ayarlar penceresindeki \"Ölçümü sıfırla\" düğmesine basın."]
        return "\n".join(lines) + "\n"

    def write_report(self) -> Path | None:
        if self.path is None:
            return None
        text = self.report_text()
        self._written = self.clock()
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8-sig", newline="\r\n") as fh:
            fh.write(text)
        tmp.replace(self.path)
        return self.path
