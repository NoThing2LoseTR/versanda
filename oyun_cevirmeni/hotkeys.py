"""Kısayol tuşları: GetAsyncKeyState ile yoklama. Oyun odaktayken de çalışır, oyuna müdahale etmez."""
from __future__ import annotations

import logging
import threading
import time

from . import winutil

log = logging.getLogger(__name__)

MODIFIERS = ("CTRL", "ALT", "SHIFT")

VK = {
    "MOUSE3": 0x04, "MOUSE4": 0x05, "MOUSE5": 0x06,
    "BACKSPACE": 0x08, "TAB": 0x09, "ENTER": 0x0D, "SHIFT": 0x10, "CTRL": 0x11, "ALT": 0x12,
    "PAUSE": 0x13, "CAPSLOCK": 0x14, "ESC": 0x1B, "SPACE": 0x20, "PAGEUP": 0x21, "PAGEDOWN": 0x22,
    "END": 0x23, "HOME": 0x24, "LEFT": 0x25, "UP": 0x26, "RIGHT": 0x27, "DOWN": 0x28,
    "INSERT": 0x2D, "DELETE": 0x2E, "SCROLLLOCK": 0x91,
    "LSHIFT": 0xA0, "RSHIFT": 0xA1, "LCTRL": 0xA2, "RCTRL": 0xA3, "LALT": 0xA4, "RALT": 0xA5,
    # Klavye düzenine göre değişen tuşlar (Türkçe Q düzenindeki karşılıkları PRETTY'de)
    "OEM_1": 0xBA, "OEM_PLUS": 0xBB, "OEM_COMMA": 0xBC, "OEM_MINUS": 0xBD, "OEM_PERIOD": 0xBE,
    "OEM_2": 0xBF, "OEM_3": 0xC0, "OEM_4": 0xDB, "OEM_5": 0xDC, "OEM_6": 0xDD, "OEM_7": 0xDE,
    "OEM_8": 0xDF, "OEM_102": 0xE2,
}
VK.update({f"F{i}": 0x6F + i for i in range(1, 25)})
VK.update({f"NUMPAD{i}": 0x60 + i for i in range(10)})
VK.update({chr(c): c for c in range(ord("A"), ord("Z") + 1)})
VK.update({str(d): 0x30 + d for d in range(10)})

# Sanal tuş kodu → bizim adımız (tuş kaydedici için). Sol/sağ ayrımı yapan değiştiriciler hariç.
VK_NAMES = {code: name for name, code in VK.items()
            if name not in ("LSHIFT", "RSHIFT", "LCTRL", "RCTRL", "LALT", "RALT")}

ALIASES = {"CONTROL": "CTRL", "STRG": "CTRL", "ESCAPE": "ESC", "PGUP": "PAGEUP", "PGDN": "PAGEDOWN",
           "INS": "INSERT", "DEL": "DELETE", "CAPS": "CAPSLOCK", "XBUTTON1": "MOUSE4", "XBUTTON2": "MOUSE5"}

PRETTY = {
    "CTRL": "Ctrl", "ALT": "Alt", "SHIFT": "Shift", "SPACE": "Boşluk", "ESC": "Esc", "TAB": "Tab",
    "MOUSE4": "Fare yan tuşu (geri)", "MOUSE5": "Fare yan tuşu (ileri)", "MOUSE3": "Fare tekerleği",
    "CAPSLOCK": "Caps Lock", "PAGEUP": "Page Up", "PAGEDOWN": "Page Down", "BACKSPACE": "Geri sil",
    "OEM_1": "Ş", "OEM_2": "Ö", "OEM_3": "\"", "OEM_4": "Ğ", "OEM_5": "Ç", "OEM_6": "Ü", "OEM_7": "İ",
    "OEM_8": "*", "OEM_102": "<", "OEM_COMMA": ",", "OEM_PERIOD": ".", "OEM_MINUS": "-", "OEM_PLUS": "+",
}

# İşlem → arayüzdeki adı (ayarlarda ve yan penceredeki şeritte bu sırayla görünür)
ACTIONS = {
    "toggle_live_screen": "Canlı ekran çevirisini aç/kapa (yazıların üstünde şerit)",
    "translate_region": "Ekrandaki yazıları şimdi çevir (yeniden basınca kalkar)",
    "select_region": "Yalnızca bir alanı izle: alanı seç (isteğe bağlı)",
}
# Yan pencerenin kenarındaki kısayol şeridinde görünen kısa adlar
SHORT_TITLES = {
    "toggle_live_screen": "Canlı çeviri aç/kapa",
    "translate_region": "Şimdi çevir / kaldır",
    "select_region": "Alan seç",
}

# Windows'un ya da yaygın programların kullandığı kombinasyonlar
BLOCKED = {
    "ALT+F4": "oyunu kapatır",
    "ALT+TAB": "Windows pencere değiştirme",
    "ALT+ESC": "Windows pencere değiştirme",
    "CTRL+ESC": "Başlat menüsünü açar",
    "ALT+SPACE": "pencere menüsünü açar",
    "ALT+ENTER": "oyunlarda tam ekran/pencere geçişi yapar",
}
WARN = {
    "ALT+Z": "NVIDIA katmanı", "ALT+R": "NVIDIA/AMD performans katmanı", "ALT+F1": "NVIDIA ekran görüntüsü",
    "ALT+F2": "NVIDIA fotoğraf modu", "ALT+F3": "NVIDIA filtreleri", "ALT+F9": "NVIDIA kayıt",
    "ALT+F10": "NVIDIA anlık tekrar", "SHIFT+TAB": "Steam katmanı",
    "CTRL+SHIFT+M": "Discord mikrofon", "CTRL+SHIFT+D": "Discord sağırlaştır",
}


def normalize(spec: str | None) -> str:
    """"alt + x" → "ALT+X". Değiştiriciler sabit sırada (CTRL, ALT, SHIFT)."""
    if not spec:
        return ""
    parts = [ALIASES.get(p.strip().upper(), p.strip().upper()) for p in str(spec).replace(" ", "").split("+")]
    parts = [p for p in parts if p]
    mods = [m for m in MODIFIERS if m in parts]
    keys = [p for p in parts if p not in MODIFIERS]
    if not keys and mods:  # yalnızca değiştirici (ör. "CTRL+ALT")
        keys = [mods.pop()]
    return "+".join(mods + keys)


def parse_hotkey(spec: str | None) -> tuple[tuple[int, ...], int] | None:
    """"CTRL+F6" → ((VK_CONTROL,), VK_F6). Geçersizse None."""
    norm = normalize(spec)
    if not norm:
        return None
    codes = []
    for part in norm.split("+"):
        if part not in VK:
            return None
        codes.append(VK[part])
    return tuple(codes[:-1]), codes[-1]


def pretty_hotkey(spec: str | None) -> str:
    norm = normalize(spec)
    if not norm:
        return "— (atanmadı)"
    return " + ".join(PRETTY.get(p, p) for p in norm.split("+"))


def check_hotkey(spec: str, others: dict | None = None, own_name: str | None = None) -> tuple[bool, str]:
    """Kaydedilecek kombinasyonu denetler: (kabul_edilir_mi, mesaj)."""
    norm = normalize(spec)
    if parse_hotkey(norm) is None:
        return False, "Bu tuş desteklenmiyor."
    if norm in BLOCKED:
        return False, f"{pretty_hotkey(norm)} kullanılamaz ({BLOCKED[norm]})."
    for name, other in (others or {}).items():
        if name != own_name and normalize(other) == norm:
            return False, f"{pretty_hotkey(norm)} zaten '{ACTIONS.get(name, name)}' için kullanılıyor."
    notes = []
    if norm in WARN:
        notes.append(f"Dikkat: {WARN[norm]} da bu kombinasyonu kullanıyor olabilir.")
    if "+" not in norm:
        notes.append("Tek tuş oyunda başka bir işe yarıyor olabilir; Alt ile birlikte kullanmanız önerilir.")
    return True, " ".join(notes)


MOD_FLAGS = {"ALT": 0x0001, "CTRL": 0x0002, "SHIFT": 0x0004}
_NOT_REGISTRABLE = {VK["MOUSE3"], VK["MOUSE4"], VK["MOUSE5"], VK["CTRL"], VK["ALT"], VK["SHIFT"]}


def suppress_args(spec: str | None) -> tuple[int, int] | None:
    """Kombinasyon oyuna iletilmesin diye Windows'a kaydedilecekse (RegisterHotKey) (değiştiriciler, tuş).

    Yalnızca Alt'lı (Ctrl'siz) kombinasyonlar kaydedilir: Ctrl+C ya da Shift+X gibi yazı yazarken kullanılan
    kombinasyonları bütün programlardan çalmamak için. Tek tuşlar ve fare tuşları da yalnızca dinlenir."""
    norm = normalize(spec)
    parsed = parse_hotkey(norm)
    if parsed is None:
        return None
    mods, key = parsed
    names = norm.split("+")[:-1]
    if "ALT" not in names or "CTRL" in names or key in _NOT_REGISTRABLE:
        return None
    flags = 0
    for name in names:
        flags |= MOD_FLAGS[name]
    return flags, key


class HotkeyPoller(threading.Thread):
    """Kısayolları GetAsyncKeyState ile yoklar. Alt'lı kombinasyonları ayrıca Windows'a kaydeder (RegisterHotKey):
    böylece basıldıklarında tuş oyuna iletilmez. Kayıt beklendiği gibi çalışmazsa kendiliğinden yalnızca
    dinlemeye döner; kısayollar her durumda çalışır."""

    def __init__(self, on_change, interval: float = 0.015, on_warning=None, api=winutil):
        super().__init__(name="kisayollar", daemon=True)
        self.on_change = on_change    # on_change(isim, basili_mi)
        self.on_warning = on_warning  # on_warning(metin): kullanıcıya gösterilecek uyarı
        self.interval = interval
        self.api = api
        self._bindings: dict[str, tuple[tuple[int, ...], int]] = {}
        self._specs: dict[str, str] = {}
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self.paused = False           # tuş kaydedilirken kısayollar tetiklenmesin (ve pencereye iletilsin)
        self.suppress = True          # Alt'lı kısayollar oyuna iletilmesin
        self.registered: dict[str, int] = {}   # isim → RegisterHotKey kimliği (yalnızca bu iş parçacığında)
        self._reg_dirty = True
        self._reg_state = (False, True)        # son kayıttaki (paused, suppress)
        self._reported: set[tuple[str, str]] = set()
        self._mismatch = 0
        self._seen_down: dict[str, float] = {}   # yoklamanın tuşu en son basılı gördüğü an

    def set_bindings(self, mapping: dict) -> list[str]:
        parsed = {}
        specs = {}
        invalid = []
        for name, spec in (mapping or {}).items():
            if not spec:
                continue
            key = parse_hotkey(spec)
            if key is None:
                invalid.append(f"{name}={spec}")
            else:
                parsed[name] = key
                specs[name] = normalize(spec)
        with self._lock:
            self._bindings = parsed
            self._specs = specs
            self._reg_dirty = True
        if invalid:
            log.warning("Geçersiz kısayollar: %s", invalid)
        return invalid

    def stop(self) -> None:
        self._stop_event.set()

    def _warn(self, text: str) -> None:
        if self.on_warning:
            try:
                self.on_warning(text)
            except Exception:
                log.exception("Kısayol uyarısı gösterilemedi")

    def sync_registrations(self) -> None:
        """Alt'lı kısayolları Windows'a kaydeder ya da kaydı kaldırır. Yalnızca yoklama iş parçacığından çağrılır."""
        state = (bool(self.paused), bool(self.suppress))
        with self._lock:
            if not self._reg_dirty and state == self._reg_state:
                return
            self._reg_dirty = False
            specs = dict(self._specs) if state == (False, True) else {}
        self._reg_state = state
        self.unregister_all()
        for hotkey_id, (name, spec) in enumerate(specs.items(), start=1):
            args = suppress_args(spec)
            if args is None:
                continue
            ok, err = self.api.register_hotkey(hotkey_id, *args)
            if ok:
                self.registered[name] = hotkey_id
                continue
            log.warning("Kısayol Windows'a kaydedilemedi (%s=%s, hata %s); oyuna da iletilecek", name, spec, err)
            if (name, spec) not in self._reported:
                self._reported.add((name, spec))
                self._warn(f"{pretty_hotkey(spec)} ({ACTIONS.get(name, name)}) başka bir programda da "
                           "kayıtlı; basınca tuş oyuna da gidebilir. Gerekirse Ayarlar > Kısayollar'dan değiştirin.")

    def unregister_all(self) -> None:
        for hotkey_id in self.registered.values():
            try:
                self.api.unregister_hotkey(hotkey_id)
            except Exception:
                pass
        self.registered.clear()

    def check_hotkey_messages(self, ids: list[int]) -> None:
        """Windows bir kayıtlı kısayolu bildirdiyse tuşun basılı göründüğünü doğrular. Görünmüyorsa (beklenmedik
        Windows davranışı) iki kez üst üste olunca gizlemeyi bırakır: kısayollar yoklamayla çalışmaya devam eder."""
        if not ids or not self.suppress:
            return
        by_id = {hotkey_id: name for name, hotkey_id in self.registered.items()}
        with self._lock:
            bindings = dict(self._bindings)
        now = time.monotonic()
        for hotkey_id in ids:
            name = by_id.get(hotkey_id)
            if name not in bindings:
                continue
            if self.api.key_down(bindings[name][1]) or now - self._seen_down.get(name, -1e9) < 0.5:
                self._mismatch = 0
            else:
                self._mismatch += 1
        if self._mismatch >= 2:
            log.warning("Kayıtlı kısayollar tuş durumunu gizliyor; yalnızca dinlemeye dönülüyor")
            self.suppress = False
            self.sync_registrations()
            self._warn("Bu bilgisayarda kısayolları oyundan gizleme çalışmadı; kısayollar yine çalışır ama "
                       "tuşlar oyuna da gider (ör. Alt + X'teki X).")

    def run(self) -> None:
        if not winutil.IS_WIN:
            return
        state: dict[str, bool] = {}
        winutil.set_thread_priority(winutil.THREAD_PRIORITY_HIGHEST)   # program düşük öncelikte de kısayol anında
        try:
            self.api.ensure_message_queue()
        except Exception:
            log.exception("İleti kuyruğu açılamadı")
        try:
            while not self._stop_event.is_set():
                try:
                    self.sync_registrations()
                except Exception:
                    log.exception("Kısayol kaydı hatası")
                with self._lock:
                    items = list(self._bindings.items())
                for name, (mods, key) in items:
                    try:
                        down = (not self.paused and self.api.key_down(key)
                                and all(self.api.key_down(m) for m in mods))
                    except Exception:
                        down = False
                    if down:
                        self._seen_down[name] = time.monotonic()
                    if down != state.get(name, False):
                        state[name] = down
                        try:
                            self.on_change(name, down)
                        except Exception:
                            log.exception("Kısayol işleyicisi hata verdi")
                try:   # tuşlar yoklandıktan sonra: Windows'un bildirdiği kısayollar tutarlı mı?
                    self.check_hotkey_messages(self.api.drain_hotkey_messages())
                except Exception:
                    log.exception("Kısayol iletileri okunamadı")
                time.sleep(self.interval)
        finally:
            self.unregister_all()
