"""Canlı çeviri yalnızca izlenen program (oyun) öndeyken çalışsın.

Neden gerekli: oyundan Alt + Tab ile çıkılıp başka bir pencereye (dosya gezgini, tarayıcı) geçilince canlı çeviri açık
kalırsa oradaki yazılar okunur. Hem boşuna istek gider (Google'ın ücretsiz adresi çok isteği sınırlar, bkz.
Translator._limit_hit), hem de başka programların ekrandaki yazıları çeviri için internete gider.

Kural (emin olunamayan her durumda çeviri SÜRER):
  - Öndeki pencere bu programınsa (ayarlar, yan pencere) ya da başka bir ekrandaysa: oyun ekranı olduğu gibi
    görünüyordur, çeviri sürer.
  - Canlı çeviri açıldıktan sonra izlenen ekranda öne gelen ilk program "izlenen program" olur (oyun; tarayıcıda
    film izleniyorsa tarayıcı).
  - Sonradan öne gelen başka bir programın penceresi ekranın tamamını kaplıyor ve başlık çubuğu yoksa (başka bir
    oyun, tam ekran video, ekran kartı yazılımının katmanı) o program da izlenenlere eklenir.
  - Windows'un kendi pencereleri (dosya gezgini, masaüstü, görev çubuğu, Alt + Tab listesi, Başlat, arama) hiçbir
    zaman "izlenen program" olmaz.
  - Bunların dışında kalan pencere (dosya gezgini, Discord, tarayıcı penceresi ...) öndeyken çeviri bekler;
    izlenen program öne gelince sürer. Başka bir programı çevirmek için canlı çeviri o program öndeyken kapatılıp
    açılır (ya da ayarlardan bu davranış kapatılır: screen.pause_when_away).

Canlı çeviri masaüstünde de çalışmamalı: izlenen program ekran kartı yazılımının katmanı ("NVIDIA Overlay.exe") olur
ya da oyun simge durumuna inmişken kendi penceremiz öndeyse masaüstündeki simge adları çevrilirdi. Bunun için:
  - Oyunun üstüne çizilen katmanlar (OVERLAY_EXES) hiçbir zaman "izlenen program" olmaz.
  - Öndeki pencere oyun ekranı hakkında bir şey söylemiyorsa (kendi penceremiz, bir katman, başka ekrandaki ya da
    küçültülmüş bir pencere) SON KESİN KARAR geçerlidir: çeviri bekliyorduysa izlenen program öne gelene dek bekler.
  - Öyle bir pencere öndeyken izlenen programın ekranda duran bir penceresi kalmadıysa (simge durumuna indi, gizlendi,
    kapandı) çeviri bekler (WHY_HIDDEN).
  - Henüz izlenen program yokken ekranda yalnızca masaüstü (ve bizim pencerelerimiz) görünüyorsa çeviri başlamaz;
    bir program öne gelince başlar (WHY_DESKTOP).
  - Odak izlenen programdan öyle bir pencereye geçtiğinde SETTLE_S boyunca okunmaz: tam ekran oyun odağı yitirince
    simge durumuna iner, o an okunan kare masaüstünün yarısını gösterir.
Pencerelerin durumunu soran çağrılar (shown, at) verilmediyse ya da yanıt veremiyorsa bu kurallar işlemez: çeviri sürer.
"""
from __future__ import annotations

import os
import time

# Windows'un kabuğu: dosya gezgini pencereleriyle Alt + Tab listesi aynı süreçtedir (explorer.exe); biri "izlenen"
# sayılırsa öteki de sayılırdı
SHELL_EXES = frozenset({
    "explorer.exe", "searchhost.exe", "searchapp.exe", "startmenuexperiencehost.exe", "shellexperiencehost.exe",
    "textinputhost.exe", "lockapp.exe",
})
# Masaüstü ve görev çubuğu (program adı öğrenilemese de tanınsın)
SHELL_CLASSES = frozenset({"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"})
# Oyunun üstüne çizilen katmanlar: ekran kartı yazılımları, Windows'un oyun çubuğu, Steam katmanı. Öne
# gelmeleri oyunun önden gittiğini göstermez, "izlenen program" da olmazlar (kendi penceremiz gibi sayılırlar)
OVERLAY_EXES = frozenset({
    "nvidia overlay.exe", "nvidia share.exe", "gamebar.exe", "gamebarftserver.exe", "xboxgamebarwidgets.exe",
    "gameoverlayui.exe", "gameoverlayui64.exe", "radeonsoftware.exe",
})
EDGE_PX = 2     # "ekranı kaplıyor" derken bu kadar piksel pay bırakılır
SETTLE_S = 0.4          # odak izlenen programdan ayrılınca bu süre okunmaz (oyun simge durumuna iniyor olabilir)
ASK_EVERY_S = 0.3       # pencerelerin durumu en çok bu sıklıkta sorulur ...
ASK_EAGER_S = 1.5       # ... odak değiştikten sonraki bu süre boyunca her bakışta
SAMPLE_POINTS = ((0.5, 0.5), (0.25, 0.25), (0.75, 0.25), (0.25, 0.75), (0.75, 0.75))   # ekranın bakılan noktaları
# Bekleme nedeni öndeki bir program değilse (check'ten sonra FrontGuard.why); yan pencerede böyle yazılır
WHY_HIDDEN = "oyun ekranda değil"
WHY_DESKTOP = "ekranda oyun yok"
REASONS = frozenset({WHY_HIDDEN, WHY_DESKTOP})


def covers(window, screen) -> bool:
    """Pencere (sol, üst, sağ, alt) ekranın (x, y, genişlik, yükseklik) tamamını kaplıyor mu?"""
    left, top, right, bottom = window
    x, y, w, h = screen
    return (left <= x + EDGE_PX and top <= y + EDGE_PX
            and right >= x + w - EDGE_PX and bottom >= y + h - EDGE_PX)


def on_screen(window, screen) -> bool:
    """Pencerenin ortası bu ekranda mı?"""
    left, top, right, bottom = window
    x, y, w, h = screen
    cx, cy = (left + right) / 2.0, (top + bottom) / 2.0
    return x <= cx < x + w and y <= cy < y + h


class FrontGuard:
    """probe() -> (pencere, süreç, (sol, üst, sağ, alt), sınıf adı, başlık çubuğu var mı) ya da None
    (bkz. winutil.front_window). name_of(süreç) -> program adı ("explorer.exe"; bilinmiyorsa "").
    own_pid: bu programın süreç kimliği.
    shown(süreç, ekran) -> o programın ekranda duran bir penceresi var mı (True/False; bilinmiyorsa None;
    bkz. winutil.program_shown). at(noktalar) -> o noktalarda görünen pencereler: [(süreç, sınıf adı) | None]
    (bkz. winutil.windows_at). clock: saat (denemeler için)."""

    def __init__(self, probe=None, name_of=None, own_pid: int | None = None, shown=None, at=None, clock=None):
        self.probe = probe
        self.name_of = name_of
        self.own_pid = os.getpid() if own_pid is None else int(own_pid)
        self.shown = shown
        self.at = at
        self.clock = clock or time.monotonic
        self.targets: set[int] = set()    # izlenen programların süreç kimlikleri
        self.last_target = 0              # ... en son önde görüleni (oyunun adı buradan öğrenilir; bkz. ad_bul.py)
        self.why = ""                     # son check "bekle" dediyse nedeni: "" (önde bir program var) ya da REASONS
        self._names: dict[int, str] = {}
        self._new: list[int] = []         # son sorulduğundan beri izlenenlere eklenenler (günlük için)
        self._held: tuple[int, str] | None = None   # son kesin karar "bekle" idi: (bekleten süreç, neden)
        self._front = None                # son görülen öndeki pencere (değişti mi diye)
        self._front_t = 0.0               # ... değiştiği an
        self._left_target = False         # ... değişmeden önce önde izlenen program vardı
        self._asked: tuple[float, str, bool] | None = None    # (an, soru, yanıt): pencere durumu yanıtı saklanır

    def reset(self) -> None:
        """Canlı çeviri (yeniden) açıldı: izlenen program baştan belirlenir."""
        self.targets.clear()
        self.last_target = 0
        self._names.clear()
        self._new.clear()
        self.why = ""
        self._held = None
        self._front, self._front_t, self._left_target = None, 0.0, False
        self._asked = None

    def take_new(self) -> list[int]:
        """Son çağrıdan beri "izlenen program" olanların süreç kimlikleri (çağıran günlüğe yazar)."""
        new, self._new = self._new, []
        return new

    def watched_name(self) -> str:
        """En son önde görülen izlenen programın adı ("Remnant2-Win64-Shipping.exe"); yoksa ya da bilinmiyorsa ""."""
        return self.name(self.last_target) if self.last_target else ""

    def name(self, pid: int) -> str:
        """Sürecin program adı (bir kez sorulur); öğrenilemezse ""."""
        pid = int(pid or 0)
        if pid not in self._names:
            text = ""
            if self.name_of is not None and pid:
                try:
                    text = str(self.name_of(pid) or "")
                except Exception:  # noqa: BLE001 — ad bir kolaylık; öğrenilemezse "olağan program" sayılır
                    text = ""
            if len(self._names) > 64:
                self._names.clear()
            self._names[pid] = text
        return self._names[pid]

    def check(self, screen) -> tuple[bool, int]:
        """(önde başka bir program mı var, onun süreç kimliği). screen: izlenen ekran (x, y, genişlik, yükseklik).
        Emin olunamazsa (False, 0)."""
        self.why = ""
        if self.probe is None or not screen or len(screen) != 4 or screen[2] <= 0 or screen[3] <= 0:
            return False, 0
        info = self.probe()
        if not info:
            return False, 0                   # öndeki pencere öğrenilemedi: çeviri sürer (sonsuza dek beklenmez)
        hwnd, pid, rect, cls, captioned = info
        pid = int(pid or 0)
        if not pid:
            return False, 0
        now = self.clock()
        if (hwnd, pid) != self._front:
            self._left_target = self._front is not None and self._front[1] in self.targets
            self._front, self._front_t = (hwnd, pid), now     # (bundan sonra ASK_EAGER_S boyunca her bakışta sorulur)
        left, top, right, bottom = rect
        if pid == self.own_pid or right - left <= 0 or bottom - top <= 0 or not on_screen(rect, screen):
            # kendi penceremiz, küçültülmüş ya da ölçüsü bilinmeyen pencere, başka ekrandaki pencere
            return self._neutral(screen, now)
        if pid in self.targets:
            self._held = None
            self.last_target = pid
            return False, 0
        name = self.name(pid).lower()
        if name in OVERLAY_EXES:
            return self._neutral(screen, now)
        shell = cls in SHELL_CLASSES or name in SHELL_EXES
        if not shell and (not self.targets or (covers(rect, screen) and not captioned)):
            self.targets.add(pid)
            self._new.append(pid)
            self._held = None
            self.last_target = pid
            return False, 0
        self._held = (pid, "")
        return True, pid

    def _neutral(self, screen, now: float) -> tuple[bool, int]:
        """Öndeki pencere oyun ekranı hakkında bir şey söylemiyor: son kesin karar geçerli; o "sürsün" ise izlenen
        programın (yoksa herhangi bir programın) ekranda olup olmadığına bakılır."""
        if self._held:
            self.why = self._held[1]
            return True, self._held[0]
        if self.targets:
            if self._ask("gizli", screen, now):
                self.why = WHY_HIDDEN
                return True, 0
            if self._left_target and self.shown is not None and now - self._front_t < SETTLE_S:
                return True, 0                # odak yeni ayrıldı: oyun simge durumuna iniyor olabilir
            return False, 0
        if self._ask("masaüstü", screen, now):
            self.why = WHY_DESKTOP
            return True, 0
        return False, 0

    def _ask(self, what: str, screen, now: float) -> bool:
        """Pencerelerin durumunu sorar (yanıt kısa süre saklanır: her bakışta bütün pencereler dolaşılmasın)."""
        last = self._asked
        if (last is not None and last[1] == what and now - self._front_t >= ASK_EAGER_S
                and 0 <= now - last[0] < ASK_EVERY_S):
            return last[2]
        value = self._all_hidden(screen) if what == "gizli" else self._desktop_only(screen)
        self._asked = (now, what, value)
        return value

    def _all_hidden(self, screen) -> bool:
        """İzlenen programların hiçbirinin ekranda duran penceresi kalmadı mı? Emin olunamazsa False."""
        if self.shown is None:
            return False
        for pid in self.targets:
            try:
                state = self.shown(pid, screen)
            except Exception:  # noqa: BLE001 — sorulamadıysa "görünüyor" sayılır
                state = None
            if state is not False:
                return False
        return True

    def _desktop_only(self, screen) -> bool:
        """İzlenen ekranda yalnızca masaüstü (Windows'un kendi pencereleri, bizim pencerelerimiz, katmanlar) mı
        görünüyor? Emin olunamazsa False."""
        if self.at is None:
            return False
        x, y, w, h = screen
        points = [(int(x + w * fx), int(y + h * fy)) for fx, fy in SAMPLE_POINTS]
        try:
            found = self.at(points)
        except Exception:  # noqa: BLE001 — sorulamadıysa "bir program var" sayılır
            return False
        if not found or len(found) != len(points):
            return False
        for item in found:
            if not item:
                return False                  # o noktada ne olduğu bilinmiyor
            pid, cls = int(item[0] or 0), str(item[1] or "")
            if pid == self.own_pid or cls in SHELL_CLASSES:
                continue
            name = self.name(pid).lower() if pid else ""
            if name in SHELL_EXES or name in OVERLAY_EXES:
                continue
            return False                      # ekranda bir program görünüyor (ya da adı öğrenilemedi)
        return True
