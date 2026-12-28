"""Windows API yardımcıları (ctypes). Windows dışında hiçbir şey yapmazlar."""
from __future__ import annotations

import ctypes
import sys
import time

IS_WIN = sys.platform == "win32"

GWL_STYLE = -16
GWL_EXSTYLE = -20
WS_CAPTION = 0x00C00000
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_NOOWNERZORDER = 0x0200
ERROR_ALREADY_EXISTS = 183
ERROR_ACCESS_DENIED = 5

GA_ROOT = 2
DWMWA_CLOAKED = 14

# Kendi pencerelerimizin GÖRÜNEN kısmı (bkz. own_window_rects)
OWN_CELL_PX = 32            # pencere bu boyda karelere bölünür, her karenin ortasında "en üstte kim var" diye bakılır
OWN_MAX_CELLS = 48          # ... bir yönde en çok bu kadar kare (büyük pencerede kareler büyür)
OWN_RECHECK_S = 2.0         # pencerelerin dizilişi değişmese de bu sürede bir yeniden bakılır
_own_state: dict = {"sig": None, "t": -1e9, "out": []}
# Ekran görüntülerinden gizlenmesi istenen pencerelerimiz (çeviri şeritlerinin katmanı, bildirim). Gizleme işe yaramasa
# da (eski Windows 10) ya da FPS deneyi sırasında kapatılsa da bunların altı okunmaz yapılmaz: katman bütün ekranı kaplar
_capture_hidden: set[int] = set()

user32 = None
kernel32 = None
_dwmapi = None
_get_ex = None
_get_style = None
_set_ex = None
_mutex = None

if IS_WIN:
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _get_ex = getattr(user32, "GetWindowLongPtrW", None) or user32.GetWindowLongW
    _set_ex = getattr(user32, "SetWindowLongPtrW", None) or user32.SetWindowLongW
    _get_ex.restype = ctypes.c_ssize_t
    _get_ex.argtypes = [wintypes.HWND, ctypes.c_int]
    _get_style = _get_ex                  # (aynı işlev: GWL_STYLE ile pencere biçimini verir)
    _set_ex.restype = ctypes.c_ssize_t
    _set_ex.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
    user32.GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowDisplayAffinity.restype = wintypes.BOOL
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    _ENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [_ENUMPROC, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    kernel32.GetCurrentProcessId.restype = wintypes.DWORD
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, ctypes.c_uint]
    user32.GetAncestor.restype = wintypes.HWND
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                    ctypes.POINTER(wintypes.DWORD)]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_short
    user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
    user32.RegisterHotKey.restype = wintypes.BOOL
    user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.UnregisterHotKey.restype = wintypes.BOOL
    user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT,
                                    wintypes.UINT]
    user32.PeekMessageW.restype = wintypes.BOOL


def make_click_through(hwnd: int) -> None:
    """Pencereyi tıklama geçirgen, odak almayan ve görev çubuğunda görünmeyen yapar."""
    if not IS_WIN or not hwnd:
        return
    try:
        old = _get_ex(hwnd, GWL_EXSTYLE)
        ex = old | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST
        if ex & WS_EX_LAYERED:  # yalnızca katmanlı pencerede güvenli
            ex |= WS_EX_TRANSPARENT
        if ex != old:           # gereksiz yere değiştirme: her değişiklikte ekran yeniden düzenlenir
            _set_ex(hwnd, GWL_EXSTYLE, ex)
    except Exception:
        pass


def display_affinity(hwnd: int):
    if not IS_WIN or not hwnd:
        return None
    try:
        value = wintypes.DWORD(0)
        if user32.GetWindowDisplayAffinity(hwnd, ctypes.byref(value)):
            return int(value.value)
    except Exception:
        pass
    return None


def exclude_from_capture(hwnd: int):
    """Pencereyi ekran görüntülerinden gizler (kendi OCR'ımız çevirileri okumasın diye). Dönüş: gerçekten gizli
    mi (True/False); Windows dışında None."""
    if not IS_WIN or not hwnd:
        return None
    _capture_hidden.add(int(hwnd))
    try:
        if display_affinity(hwnd) == WDA_EXCLUDEFROMCAPTURE:
            return True
        user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
        return display_affinity(hwnd) == WDA_EXCLUDEFROMCAPTURE
    except Exception:
        return False


def set_capture_exclusion(hwnd: int, on: bool):
    """Pencerenin ekran görüntülerinden gizlenmesini açar ya da kapatır (FPS deneyi iki durumu karşılaştırır).
    Dönüş: şu an gizli mi (True/False); Windows dışında None."""
    if not IS_WIN or not hwnd:
        return None
    _capture_hidden.add(int(hwnd))
    try:
        user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE if on else 0)
        return display_affinity(hwnd) == WDA_EXCLUDEFROMCAPTURE
    except (OSError, AttributeError, ctypes.ArgumentError):
        return False


def set_topmost(hwnd: int) -> None:
    if not IS_WIN or not hwnd:
        return
    try:
        user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOOWNERZORDER)
    except Exception:
        pass


def foreground_window() -> int:
    if not IS_WIN:
        return 0
    try:
        return int(user32.GetForegroundWindow() or 0)
    except Exception:
        return 0


def set_app_id(app_id: str) -> bool:
    """Windows'a bu sürecin hangi programa ait olduğunu söyler: görev çubuğunda pythonw.exe'nin değil
    pencerenin kendi simgesi görünür, pencereler ayrı bir öbekte toplanır. Olmazsa False (zararsız)."""
    if not IS_WIN:
        return False
    try:
        return ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(ctypes.c_wchar_p(str(app_id))) == 0
    except Exception:  # noqa: BLE001
        return False


def _shown_windows(hidden: bool = False) -> list[tuple[int, int, tuple[int, int, int, int]]] | None:
    """Ekranda duran (görünür, simge durumunda olmayan) üst düzey pencereler, önden arkaya:
    [(pencere, süreç kimliği, (sol, üst, sağ, alt))]. hidden: gizli ve simge durumundakiler de. Windows dışında ve
    hata olursa None."""
    if not IS_WIN:
        return None
    out: list[tuple[int, int, tuple[int, int, int, int]]] = []
    try:
        def each(hwnd, _param):
            try:
                if not hidden and (not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd)):
                    return True
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                rc = wintypes.RECT()
                if pid.value and user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                    out.append((int(hwnd or 0), int(pid.value),
                                (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))))
            except Exception:  # noqa: BLE001 — bir pencere okunamadıysa ötekilere geçilir
                pass
            return True

        callback = _ENUMPROC(each)              # (çağrı bitene dek yaşamalı)
        user32.EnumWindows(callback, 0)
    except Exception:  # noqa: BLE001
        return None
    return out


DISCORD_EXES = frozenset({"discord.exe", "discordptb.exe", "discordcanary.exe"})


def discord_open() -> bool:
    """Discord çalışıyor mu? Oyun oynanırken penceresi çoğunlukla simge durumunda ya da saatin yanındadır: gizli
    pencereler de sayılır. Öğrenilemezse False."""
    pids = {pid for _hwnd, pid, _rect in _shown_windows(hidden=True) or []}
    return any(process_name(pid).lower() in DISCORD_EXES for pid in pids)


def _cloaked(hwnd: int) -> bool:
    """Pencere "görünür" sayılıyor ama Windows onu çizmiyor mu (arka plandaki Mağaza uygulamaları, başka sanal
    masaüstü)? Öğrenilemezse False."""
    global _dwmapi
    try:
        if _dwmapi is None:
            _dwmapi = ctypes.WinDLL("dwmapi")
        value = wintypes.DWORD(0)
        if _dwmapi.DwmGetWindowAttribute(wintypes.HWND(hwnd), DWMWA_CLOAKED, ctypes.byref(value),
                                         ctypes.sizeof(value)) == 0:
            return bool(value.value)
    except Exception:  # noqa: BLE001
        pass
    return False


def program_shown(pid: int, screen=None) -> bool | None:
    """Bu sürecin ekranda duran bir penceresi var mı (görünür, simge durumunda değil, en az 64x64,
    Windows'ça gizlenmemiş)? screen (x, y, genişlik, yükseklik) verilirse yalnızca ortası o ekranda olan pencereler
    sayılır. Öğrenilemezse None (çağıran "görünüyor" sayar). Tam ekran oyun odağı yitirince simge durumuna iner:
    o sırada masaüstü okunmasın diye sorulur (bkz. onde.FrontGuard)."""
    if not pid:
        return None
    windows = _shown_windows()
    if windows is None:
        return None
    for hwnd, owner, (left, top, right, bottom) in windows:
        if owner != int(pid) or right - left < 64 or bottom - top < 64:
            continue
        if screen:
            x, y, w, h = screen
            cx, cy = (left + right) / 2.0, (top + bottom) / 2.0
            if not (x <= cx < x + w and y <= cy < y + h):
                continue
        if not _cloaked(hwnd):
            return True
    return False


def windows_at(points) -> list[tuple[int, str] | None] | None:
    """Ekrandaki noktalarda en üstte görünen pencereler: her nokta için (süreç kimliği, sınıf adı) ya
    da None (öğrenilemedi). Tıklamayı geçiren saydam katmanları Windows atlar. Windows dışında ve hata olursa None."""
    if not IS_WIN:
        return None
    out: list[tuple[int, str] | None] = []
    try:
        for x, y in points:
            hwnd = user32.WindowFromPoint(wintypes.POINT(int(x), int(y)))
            if not hwnd:
                out.append(None)
                continue
            root = user32.GetAncestor(hwnd, GA_ROOT) or hwnd
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(root, ctypes.byref(pid))
            buf = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(root, buf, 128)
            out.append((int(pid.value), buf.value) if pid.value else None)
    except Exception:  # noqa: BLE001
        return None
    return out


def visible_parts(rect, on_top, cell: int = OWN_CELL_PX, max_cells: int = OWN_MAX_CELLS) -> list:
    """rect'in (sol, üst, sağ, alt) görünen kısmı, dikdörtgenler olarak: [(sol, üst, sağ, alt)].

    rect karelere bölünür; on_top(x, y) her karenin ortası için "burada bu pencere mi görünüyor" sorusunu yanıtlar.
    Yan yana görünen kareler bir aralık olur, alt alta aynı aralıklar tek dikdörtgende birleşir: tamamı görünen
    pencere tek dikdörtgen, hiç görünmeyen boş liste verir. Sınırlar en çok yarım kare (16 piksel) şaşar."""
    left, top, right, bottom = (int(v) for v in rect)
    w, h = right - left, bottom - top
    if w <= 0 or h <= 0:
        return []
    nx = min(int(max_cells), max(1, -(-w // int(cell))))
    ny = min(int(max_cells), max(1, -(-h // int(cell))))
    xs = [left + (w * i) // nx for i in range(nx + 1)]
    ys = [top + (h * j) // ny for j in range(ny + 1)]
    rows = []
    for j in range(ny):
        cy = (ys[j] + ys[j + 1]) // 2
        runs, start = [], None
        for i in range(nx):
            if on_top((xs[i] + xs[i + 1]) // 2, cy):
                if start is None:
                    start = i
            elif start is not None:
                runs.append((xs[start], xs[i]))
                start = None
        if start is not None:
            runs.append((xs[start], xs[nx]))
        rows.append(runs)
    out, open_runs = [], {}                     # açık aralık (sol, sağ) → başladığı üst kenar
    for j, runs in enumerate(rows + [[]]):
        for run in [r for r in open_runs if r not in runs]:
            out.append((run[0], open_runs.pop(run), run[1], ys[j]))
        for run in runs:
            open_runs.setdefault(run, ys[j])
    return sorted(out, key=lambda r: (r[1], r[0]))


def _owner_at(x: int, y: int) -> tuple[int, int]:
    """Ekrandaki noktada en üstte görünen üst düzey pencere ve süreci: (pencere, süreç kimliği); orada pencere
    yoksa (0, 0). Tıklamayı geçiren saydam katmanları (çeviri şeritlerinin katmanı, oyun içi katmanlar) Windows atlar."""
    hwnd = user32.WindowFromPoint(wintypes.POINT(int(x), int(y)))
    if not hwnd:
        return 0, 0
    root = user32.GetAncestor(hwnd, GA_ROOT) or hwnd
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(root, ctypes.byref(pid))
    return int(root or 0), int(pid.value)


def own_window_rects(clock=time.monotonic) -> list[tuple[int, int, int, int]]:
    """Bu programın pencerelerinin ekranda GÖRÜNEN kısımları: [(sol, üst, sağ, alt)], ekran pikseliyle.

    Canlı çeviri bunların kapladığı yeri okumaz (bkz. screen_ocr.ScreenGrabber.grab_array). Okursa:
    bir bilgisayarda yan pencere ve Ayarlar oyun ekranında, oyunun ÖNÜNDE duruyordu; program kendi Türkçe
    yazılarını İngilizce diye okuyup çeviriye gönderdi, çeviriyi yan pencereye yazdı, onu yeniden okudu (30 saniyede
    200 çeviri isteği).

    Yalnızca görünen kısım. Pencerenin tamamı sayılırsa, oyunun ARKASINDA kalmış olsa da okunmaz:
    bir bilgisayarda bir penceremiz (881x1732; Ayarlar ya da sözlük) tam ekran oyunun arkasında açık
    kalmıştı; ekranın o kısmı okunmadı, altyazıların başı kesildi ("And while you're over there" → "nile you're over there" →
    "Nile, oradasın"). Görünürlük Windows'a sorulur (bir noktada en üstte hangi pencere var: fare tıklamasının
    gideceği pencere); pencere karelere bölünür, bkz. visible_parts. Yanıt, pencerelerin dizilişi değişmedikçe
    OWN_RECHECK_S boyunca saklanır.

    Sayılmayanlar: simge durumundaki pencere, ekran görüntülerinden gizlenen ya da gizlenmesi istenmiş pencere (çeviri
    şeritlerinin katmanı: bütün ekranı kaplar, sayılsaydı hiçbir şey okunamazdı; gizleme işe yaramadıysa şeritlerin
    okunmaması için eskiden beri başka önlemler var) ve 8 pikselden dar ya da kısa olanlar. Windows dışında ve
    pencereler sayılamazsa boş liste; bir pencerenin görünürlüğü sorulamazsa o pencerenin tamamı."""
    windows = _shown_windows()
    if not windows:
        return []
    try:
        me = int(kernel32.GetCurrentProcessId())
        mine = [(hwnd, rect) for hwnd, pid, rect in windows
                if (pid == me and rect[2] - rect[0] >= 8 and rect[3] - rect[1] >= 8 and hwnd not in _capture_hidden
                    and not display_affinity(hwnd))]
    except Exception:  # noqa: BLE001 — öğrenilemezse hiçbir yer kapatılmaz (eski davranış)
        return []
    if not mine:
        _own_state.update(sig=None, out=[])
        return []
    sig, now = tuple(windows), clock()
    if sig == _own_state["sig"] and 0 <= now - _own_state["t"] < OWN_RECHECK_S:
        return list(_own_state["out"])
    out: list[tuple[int, int, int, int]] = []
    for _hwnd, rect in mine:
        def on_top(x, y):
            root, pid = _owner_at(x, y)
            if pid != me:
                return False
            if root not in _capture_hidden:
                return True
            # En üstte bildirimimiz var (ekran görüntüsünde görünmez): altındaki pencere sayılır
            for hwnd, owner, (left, top, right, bottom) in windows:
                if hwnd not in _capture_hidden and left <= x < right and top <= y < bottom:
                    return owner == me
            return False
        try:
            out.extend(visible_parts(rect, on_top))
        except Exception:  # noqa: BLE001 — sorulamadı: pencerenin tamamı
            out.append(rect)
    _own_state.update(sig=sig, t=now, out=out)
    return list(out)


def front_window() -> tuple[int, int, tuple[int, int, int, int], str, bool] | None:
    """Öndeki pencere: (pencere, süreç kimliği, (sol, üst, sağ, alt), sınıf adı, başlık çubuğu var mı).
    Öğrenilemezse None (çağıran "bilinmiyor" sayar). Koordinatlar ekran pikselidir (program DPI'ı bilir)."""
    if not IS_WIN:
        return None
    try:
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return None
        rc = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rc)):
            return None
        buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(hwnd, buf, 128)
        try:
            style = int(_get_style(hwnd, GWL_STYLE))
        except Exception:  # noqa: BLE001 — bilinmiyorsa "olağan pencere" sayılır
            style = WS_CAPTION
        captioned = (style & WS_CAPTION) == WS_CAPTION
        rect = (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
        return int(hwnd), int(pid.value), rect, buf.value, captioned
    except Exception:  # noqa: BLE001 — öndeki pencere öğrenilemezse çağıran "bilinmiyor" sayar (çeviri sürer)
        return None


def process_name(pid: int) -> str:
    """Sürecin program adı ("explorer.exe"); öğrenilemezse ""."""
    if not IS_WIN or not pid:
        return ""
    try:
        handle = kernel32.OpenProcess(0x1000, False, int(pid))   # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(520)
            size = wintypes.DWORD(520)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return buf.value.replace("/", "\\").rsplit("\\", 1)[-1]
            return ""
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001 — ad yalnızca bilgi içindir
        return ""


def restore_foreground(hwnd: int) -> None:
    if not IS_WIN or not hwnd:
        return
    try:
        if user32.IsWindow(hwnd):
            user32.SetForegroundWindow(hwnd)
    except Exception:
        pass


def key_down(vk: int) -> bool:
    if not IS_WIN:
        return False
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


def single_instance(name: str) -> bool:
    """Program zaten açıksa False döner."""
    global _mutex
    if not IS_WIN:
        return True
    try:
        _mutex = kernel32.CreateMutexW(None, False, name)
        return ctypes.get_last_error() != ERROR_ALREADY_EXISTS
    except Exception:
        return True


SYNCHRONIZE = 0x00100000


def mutex_exists(name: str) -> bool:
    """Adı verilen kilit (mutex) şu an var mı? (ör. eski sürüm açık mı)"""
    if not IS_WIN:
        return False
    try:
        kernel32.OpenMutexW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
        kernel32.OpenMutexW.restype = ctypes.c_void_p
        handle = kernel32.OpenMutexW(SYNCHRONIZE, 0, name)
        if handle:
            kernel32.CloseHandle(ctypes.c_void_p(handle))
            return True
        # Yönetici olarak açılmış bir pencerenin kilidi: var ama açmaya iznimiz yok
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    except Exception:
        pass
    return False


# --- kısayolların oyuna iletilmemesi (RegisterHotKey) ------------------------------------------
# Kayıtlı bir kombinasyona basılınca Windows tuşu etkin pencereye (oyuna) göndermez; böylece ör. Alt+V'ye
# basınca oyun V'nin kendi işini yapmaz. Tuş durumu (GetAsyncKeyState) yine
# güncellendiği için basılı tutma/bırakma yoklamayla izlenmeye devam eder.
WM_HOTKEY = 0x0312
PM_NOREMOVE = 0x0000
PM_REMOVE = 0x0001


BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
THREAD_PRIORITY_HIGHEST = 2
THREAD_PRIORITY_BELOW_NORMAL = -1


def set_low_process_priority() -> bool:
    """Programı 'normalin altı' önceliğe alır: ekran okuma gibi ağır işler oyunun işlemci payını yemesin."""
    if not IS_WIN:
        return False
    try:
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        return bool(kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), BELOW_NORMAL_PRIORITY_CLASS))
    except Exception:
        return False


D3DKMT_SCHEDULINGPRIORITYCLASS_BELOW_NORMAL = 1
D3DKMT_SCHEDULINGPRIORITYCLASS_NORMAL = 2


def set_gpu_priority(low: bool) -> bool:
    """Programın ekran kartındaki zamanlama önceliği (D3DKMTSetProcessSchedulingPriorityClass): low True ise
    "normalin altı" (programın işleri oyununkilerden sonra gelsin), False ise Windows'un varsayılanı "normal"."""
    if not IS_WIN:
        return False
    try:
        fn = ctypes.WinDLL("gdi32").D3DKMTSetProcessSchedulingPriorityClass
        fn.argtypes = [wintypes.HANDLE, ctypes.c_int]
        fn.restype = ctypes.c_long   # NTSTATUS: 0 başarılı
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        level = D3DKMT_SCHEDULINGPRIORITYCLASS_BELOW_NORMAL if low else D3DKMT_SCHEDULINGPRIORITYCLASS_NORMAL
        return fn(kernel32.GetCurrentProcess(), level) == 0
    except (OSError, AttributeError, ctypes.ArgumentError):   # eski Windows: işlev yok
        return False


def set_low_gpu_priority() -> bool:
    """Ekran kartında da programın işleri oyunun işlerinden sonra gelsin: oyunun karesi programı beklemesin."""
    return set_gpu_priority(True)


def set_thread_priority(level: int) -> bool:
    """Çağıran iş parçacığının önceliği (ör. kısayol yoklaması düşük öncelikli süreçte de anında çalışsın)."""
    if not IS_WIN:
        return False
    try:
        kernel32.GetCurrentThread.restype = wintypes.HANDLE
        kernel32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
        return bool(kernel32.SetThreadPriority(kernel32.GetCurrentThread(), int(level)))
    except Exception:
        return False


def ensure_message_queue() -> None:
    """Çağıran iş parçacığına bir Windows ileti kuyruğu açtırır (RegisterHotKey için gerekli)."""
    if not IS_WIN:
        return
    msg = wintypes.MSG()
    user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_NOREMOVE)


def register_hotkey(hotkey_id: int, modifiers: int, vk: int) -> tuple[bool, int]:
    """(başarılı_mı, hata_kodu). Kayıt, çağıran iş parçacığına bağlıdır; aynı iş parçacığından kaldırılmalı."""
    if not IS_WIN:
        return False, 0
    ok = bool(user32.RegisterHotKey(None, int(hotkey_id), int(modifiers), int(vk)))
    return ok, (0 if ok else ctypes.get_last_error())


def unregister_hotkey(hotkey_id: int) -> None:
    if IS_WIN:
        user32.UnregisterHotKey(None, int(hotkey_id))


def drain_hotkey_messages() -> list[int]:
    """Kuyruktaki WM_HOTKEY iletilerini alır ve kimliklerini döndürür (işi tuş yoklaması yapar)."""
    if not IS_WIN:
        return []
    msg = wintypes.MSG()
    ids = []
    while user32.PeekMessageW(ctypes.byref(msg), None, WM_HOTKEY, WM_HOTKEY, PM_REMOVE):
        ids.append(int(msg.wParam))
    return ids


def open_folder(path: str) -> None:
    if IS_WIN:
        try:
            import os
            os.startfile(path)  # noqa: S606 - kullanıcının kendi klasörünü Gezgin'de açar
        except Exception:
            pass


def show_in_folder(path: str) -> None:
    """Dosyayı Gezgin'de, bulunduğu klasörde seçili olarak gösterir (olmazsa klasörü açar)."""
    if not IS_WIN:
        return
    try:
        import subprocess
        subprocess.Popen(["explorer", "/select,", str(path)])  # noqa: S603,S607 - kullanıcının kendi dosyası
    except Exception:
        try:
            import os
            open_folder(os.path.dirname(str(path)))
        except Exception:
            pass


def message_box(text: str, title: str) -> None:
    if IS_WIN:
        try:
            user32.MessageBoxW(None, text, title, 0x40)
            return
        except Exception:
            pass
    print(f"{title}: {text}")
