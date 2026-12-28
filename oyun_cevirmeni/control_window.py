"""Ayarlar penceresi (beş sekme: Çeviri, Görünüm, Kısayollar, Bilgisayar, Geçmiş), görünüm (tema) ve kısayol
kaydedici.

Pencerenin düzeni: önceki düzende her şey tek
"Genel" sayfasındaydı ve yazılar iki ayrı boydaydı: biçimli etiketler iri (ana ekranın ölçeğiyle), kutular ve düğmeler
küçük (pencerenin durduğu yan ekranın ölçeğiyle). Artık bütün yazılar PİKSEL ölçüsüyle ve pencerenin durduğu ekranın
ölçeğine göre çizilir (bkz. build_style, ScaledWindow): hepsi aynı boyda."""
from __future__ import annotations

import html
import time

from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtGui import QFont, QGuiApplication, QTextCursor
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QGridLayout, QHBoxLayout, QLabel, QPushButton,
                               QRadioButton, QScrollArea, QTabWidget, QTextBrowser, QVBoxLayout, QWidget)

from . import __version__, duzen, edition, guncelle_ag, langs
from .config import APP_DIR, ignored_regions
from .gorunum import ScaledWindow, apply_dark_theme, hint, repolish, section  # noqa: F401  (apply_dark_theme: app.py)
from .hotkeys import ACTIONS, VK_NAMES, normalize, pretty_hotkey
from .side_window import STRIP_EDGES

KIND_STYLE = {"screen": ("EKRAN", "#4fc3f7"), "info": ("BİLGİ", "#b0bec5"), "error": ("HATA", "#ef5350")}
LEVEL_COLOR = {"ok": "#81c784", "info": "#b0bec5", "warn": "#ffb74d", "error": "#e57373", "off": "#9e9e9e"}
STATUS_ROWS = [("ocr", "Ekran okuma"), ("ceviri", "Çeviri")]
TRANSLATION_MODES = [   # (ayardaki değer, seçeneğin başlığı)
    ("online", "Çevrim içi (Google)"),
    ("offline", "Çevrim dışı (bilgisayarda)"),
]
MODE_HINTS = {          # seçeneğin altındaki kısa açıklama (ayrıntısı fareyle üstüne gelince: MODE_TIPS)
    "online": "Google çevirir; gecikirse aynı yazıyı Microsoft çevirir. İnternet gerekir.",
    "fast": "Yeni yazı önce bilgisayardaki modelle gösterilir, Google'ınki gelince değişir.",
    "offline": "Bilgisayarınızdaki model çevirir. İnternet gerekmez; çevirisi daha zayıftır.",
}
# "Hızlı" kip (yeni yazı önce bilgisayardaki modelle gösterilir, Google'ınki gelince yerine geçer) listede
# YOK: okunmaya başlanan çeviri değişirse baştan okumak gerekir, o sırada konuşma ekrandan gider.
# Çeviri gösterildikten sonra değişmez; çevrim içi yolun kendisi hızlandırılır.
# Kip duruyor: ayarlar.json'da "translator" > "mode": "fast" yazan (önceden seçmiş olan) için listede görünür.
FAST_MODE = ("fast", "Hızlı (deneysel)")
MODE_TIPS = {
    "online": "Çevrim içi: Google çevirir (daha doğru; internet gerekir). Google gecikirse aynı yazı Microsoft'a da "
              "sorulur, hangisi önce gelirse o gösterilir. Google istekleri sınırlarsa program kendiliğinden "
              "Microsoft'a, internet hiç yoksa çevrim dışı modele geçer; düzelince geri döner.",
    "fast": "Hızlı (deneysel): ekrandaki yeni yazı önce bilgisayarınızdaki modelle çevrilip hemen gösterilir; "
            "Google'ın çevirisi gelince (yarım saniye kadar sonra) onun yerine geçer, yani okurken yazı değişir. "
            "Model gerekir (~650 MB bir kez indirilir).",
    "offline": "Çevrim dışı: yalnızca bilgisayarınızdaki model çevirir (internet gerekmez). Çevirisi Google kadar "
               "iyi değildir ve uzun açıklamalarda daha yavaştır. Model işlemcide çalışır (ekran kartını oyun "
               "kullandığı için orada çok yavaşlıyordu).",
}
# (Deneysel "kareyi elde tut" kutusu kaldırıldı: FPS deneyinde işe yaramadı.)
# önde başka bir programın penceresi varken canlı çeviri bekler (bkz. onde.py).
AWAY_FEATURE = (
    "screen.pause_when_away", "Oyun önde değilken canlı çeviriyi beklet",
    ("Açıkken, oyun ekranında öne başka bir programın penceresi (dosya gezgini, Discord, tarayıcı) gelince canlı "
     "çeviri bekler: o programın yazıları okunmaz, çeviri için internete gönderilmez. Oyuna dönünce kendiliğinden "
     "sürer. Başka bir programı çevirmek için canlı çeviriyi o program öndeyken kapatıp açın. Oyundayken "
     "\"bekliyor\" yazıp çevirmiyorsa bu kutuyu kapatın."))
# canlı çeviride ekran WGC ile yakalanır (bkz. yakala_wgc.py). Sorun
# çıkarsa bu kutu kapatılır, yakalama eski yöntemle (DXGI) çalışır.
WGC_FEATURE = (
    "screen.wgc", "FPS sayacı düşmesin (yeni ekran yakalama)",
    ("Açıkken canlı çeviri ekranı Windows'un yeni yakalama yöntemiyle (WGC) alır: denemede oyunun FPS "
     "sayacı 59'a değil 103'e indi. Yalnızca Windows 11'de kullanılır; açılması 1-3 saniye sürer, o sırada ve bir "
     "sorun çıkarsa program kendiliğinden eski yönteme döner. Yeni yöntemde yazılar okunmuyor, geç geliyor ya da "
     "program kendi çevirisini çeviriyorsa bu kutuyu kapatın: yakalama eski yöntemle çalışır."))
FEATURES = [   # (ayar, kutunun yazısı[, ayrıntı: fareyle üstüne gelince]); yazılar kısa: pencere dikey ekrana sığsın
    ("features.live_screen", "Canlı çeviri (her yazının üstüne çevirisi)", "Ekranı sürekli izler."),
    ("screen.strip_over", "Çeviriyi İngilizce yazının tam üstüne yaz",
     "Kapalıysa çeviri yazının üstüne ya da yanına yazılır."),
    ("screen.previous_line", "Önceki diyalog satırı 3 sn soluk kalsın",
     "Diyalog ilerleyince önceki satırın çevirisi yenisinin üstünde 3 saniye soluk durur."),
    ("features.overlay", "Çevirileri oyun ekranında göster"),
    ("ui.mini_on_top", "3 satırlık pencere hep üstte kalsın"),
    # Güncelleme bölümünde durur (bkz. config.fresh_start)
    ("guncelleme.ayarlari_koru", "Güncellerken ayarlarımı koru",
     "Açıkken güncelleme ayarlarınıza dokunmaz. Kapatırsanız bir sonraki sürüm başlangıç ayarlarıyla açılır (bir "
     "kez); eski ayarlarınız 'yedek' klasörüne kopyalanır. Sözlüğünüz ve çeviri belleğiniz her durumda kalır."),
    ("guncelleme.otomatik", "Yeni sürümü kendiliğinden denetle (her açılışta)",
     "Program her açıldığında, kısa süre sonra bir kez, yeni sürüm çıkmış mı diye bakar ve haber verir. Kendiliğinden "
     "indirmez, kurmaz. Yalnızca programın GitHub sayfasındaki küçük bir dosya okunur; bilgisayarınızdan bir şey "
     "gönderilmez."),
    AWAY_FEATURE,
    WGC_FEATURE,
    ("screen.debug_dump", "Tanı kaydı tut ('tani' klasörü)",
     "Okunan ekran parçaları, okunan satırlar ve okuyucunun her bakışta ne yaptığı (kayit_*.bin; ekran görüntüsü "
     "içermez) program klasöründeki 'tani' klasörüne kaydedilir. Çeviri gecikir ya da yazılar bölünürse bu klasörü "
     "gönderin; işiniz bitince kapatın."),
    #
    ("translator.offline_use_online_cache", "Çevrim dışıyken internetten gelmiş çevirileri kullan",
     "Açıkken, çevrim dışı kipte daha önce internetten (Google ya da Microsoft) çevrilmiş yazı bellekten gelir; "
     "bilgisayardaki model yalnızca yeni yazıyı çevirir. İki kipin çevirisini yan yana karşılaştırmak için kapatın."),
    ("translator.game_glossary", "Oyun sözlüğünü kullan (adlar çevrilmez)",
     "Oyuna özgü adlar (Mudtooth, Ward 13) çevrilmez, terimler (Relic, Concoction) hep aynı karşılıkla çevrilir. "
     "Kendi satırlarınızı \"Sözlüğü düzenle\" ile eklersiniz: iki kutu (İngilizcesi, Türkçesi), ortada \"çevrilir / "
     "çevrilmez\" düğmesi."),
]
# Kutunun altında görünen kısa açıklama (yoksa yalnızca fareyle üstüne gelince çıkan ayrıntı vardır)
UPDATE_HINT = ("Yeni sürümün zip dosyasını indirdikten sonra buradan seçin: program eski dosyalarını yedekler, "
               "yenilerini yerine koyar ve yeniden açılır. Zip'i açmanız, kur.bat'ı çalıştırmanız gerekmez; "
               "ayarlarınız, çeviri belleğiniz ve sözlüğünüz yerinde kalır.")
UPDATE_HINT_ONLINE = ("Yeni sürüm çıkınca program haber verir; \"Güncellemeyi denetle\" ile şimdi de bakabilirsiniz. "
                      "Siz istemeden hiçbir şey inmez, kurulmaz. Güncellerken program eski dosyalarını yedekler, "
                      "yenilerini yerine koyar ve yeniden açılır; ayarlarınız, çeviri belleğiniz ve sözlüğünüz "
                      "yerinde kalır. İndirdiğiniz bir zip'i elle de seçebilirsiniz.")
FEATURE_HINTS = {
    "guncelleme.ayarlari_koru": "Kapatırsanız sonraki sürüm başlangıç ayarlarıyla açılır (bir kez; eskisi yedeklenir).",
    "features.live_screen": "Ekranı sürekli izler, her yazının üstüne çevirisini koyar.",
    "screen.pause_when_away": "Öne başka bir pencere gelince onun yazıları okunmaz; oyuna dönünce sürer. Oyun simge "
                              "durumuna inince ya da ekranda yalnızca masaüstü varken de bekler.",
    "screen.strip_over": "Kapalıysa çeviri yazının üstüne ya da yanına yazılır.",
    "screen.previous_line": "Diyalog ilerleyince önceki satırın çevirisi yenisinin üstünde kısa süre durur.",
    "screen.wgc": "Yazılar okunmuyor ya da geç geliyorsa kapatın.",
    "screen.debug_dump": "Sorun olursa \"Deneme paketi hazırla\" bu kayıtları da pakete koyar; işiniz bitince kapatın.",
    "translator.offline_use_online_cache": "Model yalnızca yeni yazıyı çevirir. İki kipi karşılaştırırken kapatın.",
    "translator.game_glossary": "Mudtooth, Ward 13 gibi adlar olduğu gibi kalır; Relic, Concoction hep aynı çevrilir.",
}
# Hangi kutu hangi sekmede, hangi başlığın altında (sırayla)
FEATURE_PLACES = {
    "translation": [("Canlı çeviri", ["features.live_screen", "screen.pause_when_away"])],
    "look": [("Oyun ekranındaki çeviriler", ["features.overlay", "screen.strip_over", "screen.previous_line"])],
    "computer": [("Gelişmiş", ["screen.wgc", "screen.debug_dump"])],
}
TABS = (("translation", "Çeviri"), ("look", "Görünüm"), ("keys", "Kısayollar"), ("computer", "Bilgisayar"),
        ("log", "Geçmiş"))
TAB_ALIASES = {"general": "translation"}        # (eski "Genel" sekmesinin adıyla çağıranlar için)


def _iv(value) -> int:
    """Qt enum ya da tamsayıyı tamsayıya çevirir (PySide6 sürümlerine dayanıklı)."""
    try:
        return int(value)
    except TypeError:
        return int(value.value)


def _modifier_names(mods) -> list[str]:
    names = []
    if mods & Qt.KeyboardModifier.ControlModifier:
        names.append("CTRL")
    if mods & Qt.KeyboardModifier.AltModifier:
        names.append("ALT")
    if mods & Qt.KeyboardModifier.ShiftModifier:
        names.append("SHIFT")
    return names


class HotkeyDialog(QDialog):
    """Kullanıcının bastığı tuş kombinasyonunu kaydeder."""

    MODIFIER_KEYS = tuple(_iv(k) for k in (Qt.Key.Key_Control, Qt.Key.Key_Shift, Qt.Key.Key_Alt,
                                           Qt.Key.Key_Meta, Qt.Key.Key_AltGr))

    def __init__(self, parent, title: str, current: str, validator):
        super().__init__(parent)
        self.setWindowTitle("Kısayol ata")
        self.spec: str | None = None
        self._validator = validator
        lay = QVBoxLayout(self)
        head = QLabel(f"<b>{html.escape(title)}</b>")
        head.setTextFormat(Qt.TextFormat.RichText)
        lay.addWidget(head)
        lay.addWidget(QLabel("Yeni kombinasyona basın (ör. Alt + X). Fare yan tuşları da olur. Esc: iptal"))
        self.preview = QLabel(pretty_hotkey(current))
        big = QFont("Segoe UI")
        big.setPointSize(18)
        big.setBold(True)
        self.preview.setFont(big)
        lay.addWidget(self.preview)
        self.message = QLabel("")
        self.message.setWordWrap(True)
        self.message.setStyleSheet("color: #ffb74d;")
        lay.addWidget(self.message)
        row = QHBoxLayout()
        self.btn_cancel = QPushButton("İptal")
        self.btn_save = QPushButton("Kaydet")
        for btn in (self.btn_cancel, self.btn_save):
            btn.setAutoDefault(False)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # Boşluk/Enter düğmeye değil kaydediciye gitsin
        self.btn_save.setEnabled(False)
        self.btn_cancel.clicked.connect(lambda: self.reject())
        self.btn_save.clicked.connect(lambda: self.accept())
        row.addStretch(1)
        row.addWidget(self.btn_cancel)
        row.addWidget(self.btn_save)
        lay.addLayout(row)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.resize(460, 200)

    def candidate(self, spec: str) -> None:
        ok, note = self._validator(spec)
        self.preview.setText(pretty_hotkey(spec))
        self.message.setText(note)
        self.spec = normalize(spec) if ok else None
        self.btn_save.setEnabled(ok)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        key = _iv(event.key())
        if key in self.MODIFIER_KEYS:
            mods = _modifier_names(event.modifiers())
            self.preview.setText(" + ".join(pretty_hotkey(m) for m in mods) + " + …")
            return
        if key == _iv(Qt.Key.Key_Escape) and not _modifier_names(event.modifiers()):
            self.reject()
            return
        try:
            vk = int(event.nativeVirtualKey())
        except Exception:
            vk = 0
        name = VK_NAMES.get(vk)
        if not name:
            self.message.setText("Bu tuş desteklenmiyor, başka bir tuş deneyin.")
            return
        self.candidate("+".join(_modifier_names(event.modifiers()) + [name]))

    def mousePressEvent(self, event) -> None:  # noqa: N802
        button = event.button()
        if button == Qt.MouseButton.BackButton:
            name = "MOUSE4"
        elif button == Qt.MouseButton.ForwardButton:
            name = "MOUSE5"
        elif button == Qt.MouseButton.MiddleButton:
            name = "MOUSE3"
        else:
            super().mousePressEvent(event)
            return
        self.candidate("+".join(_modifier_names(QGuiApplication.keyboardModifiers()) + [name]))


class _WheelGuard(QObject):
    """Kaydırılan ayarlar sayfasında fare tekerleği açılır listenin seçimini değiştirmez, sayfayı kaydırır.
    Sayfa kaydırılabilir olunca tekerlek üstünden geçtiği listeyi değiştiriyordu (ekran okuma dili
    Türkçe olmuş, oyun yazıları "Eşc Back", "FİRE" diye okunuyordu)."""

    def __init__(self, area):
        super().__init__()
        self.area = area

    def eventFilter(self, obj, event):
        if event.type() != QEvent.Type.Wheel:
            return False
        bar = self.area.verticalScrollBar() if self.area is not None else None
        if bar is not None:
            dy = event.angleDelta().y()
            bar.setValue(bar.value() - round(dy / 120 * max(1, bar.singleStep()) * 3))
        return True


class _Card(QWidget):
    """Tıklanabilen çerçeveli kutu (seçenek kartı)."""
    clicked = Signal()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        self.clicked.emit()


class ModeChoice(QWidget):
    """Birkaç seçenekten biri: her seçenek başlığı ve açıklamasıyla büyük bir kart olarak görünür.

    Açılır liste (QComboBox) gibi kullanılır: addItem, insertItem, findData, currentData, setCurrentIndex,
    currentIndexChanged. Çeviri kipi önceden açılır listeydi; iki seçenek için liste açmak gereksizdi ve
    seçeneklerin ne anlama geldiği ancak fareyle üstüne gelince okunabiliyordu."""
    currentIndexChanged = Signal(int)

    def __init__(self, hints: dict | None = None):
        super().__init__()
        self._hints = dict(hints or {})
        self._options: list[list] = []            # [başlık, değer, kart, düğme]
        self._idx = -1
        self._lay = QVBoxLayout(self)
        self._lay.setContentsMargins(0, 0, 0, 0)
        self._lay.setSpacing(8)

    @property
    def _items(self) -> list[tuple]:
        return [(title, data) for title, data, _card, _radio in self._options]

    def addItem(self, title: str, data=None) -> None:  # noqa: N802
        self.insertItem(len(self._options), title, data)

    def insertItem(self, index: int, title: str, data=None) -> None:  # noqa: N802
        index = max(0, min(int(index), len(self._options)))
        card = _Card()
        card.setObjectName("kart")
        card.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)   # (çerçevesi ve zemini biçim sayfasından)
        card.setCursor(Qt.CursorShape.PointingHandCursor)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 8, 12, 10)
        lay.setSpacing(0)
        radio = QRadioButton(title)
        radio.setAutoExclusive(False)             # (kartlar ayrı kutularda: tek seçim burada sağlanır)
        duzen.let_shrink(radio)
        lay.addWidget(radio)
        text = self._hints.get(data)
        if text:
            lay.addWidget(hint(text, indent=True))
        card.clicked.connect(lambda d=data: self._pick(d))
        radio.clicked.connect(lambda _checked=False, d=data: self._pick(d))
        self._options.insert(index, [title, data, card, radio])
        self._lay.insertWidget(index, card)
        if self._idx < 0:
            self._idx = 0
        elif index <= self._idx:
            self._idx += 1
        self._show_current()

    def _pick(self, data) -> None:
        index = self.findData(data)
        if index == self._idx:
            self._show_current()                  # (seçili düğmeye yeniden tıklandı: işareti kalkmasın)
        else:
            self.setCurrentIndex(index)

    def _show_current(self) -> None:
        for i, (_title, _data, card, radio) in enumerate(self._options):
            on = i == self._idx
            radio.blockSignals(True)
            radio.setChecked(on)
            radio.blockSignals(False)
            card.setProperty("secili", "true" if on else "false")
            repolish(card)

    def count(self) -> int:
        return len(self._options)

    def itemData(self, index: int):  # noqa: N802
        return self._options[index][1] if 0 <= index < len(self._options) else None

    def itemText(self, index: int) -> str:  # noqa: N802
        return self._options[index][0] if 0 <= index < len(self._options) else ""

    def findData(self, data) -> int:  # noqa: N802
        for i, option in enumerate(self._options):
            if option[1] == data:
                return i
        return -1

    def currentIndex(self) -> int:  # noqa: N802
        return self._idx

    def currentData(self):  # noqa: N802
        return self.itemData(self._idx)

    def setCurrentIndex(self, index: int) -> None:  # noqa: N802
        if index == self._idx or not 0 <= index < len(self._options):
            return
        self._idx = index
        self._show_current()
        if not self.signalsBlocked():
            self.currentIndexChanged.emit(index)


class SettingsWindow(ScaledWindow):
    feature_toggled = Signal(str, bool)          # ayar yolu, değer
    ocr_lang_changed = Signal(str)
    game_screen_changed = Signal(int)
    font_size_changed = Signal(int)
    hotkey_record_requested = Signal(str)
    hotkey_clear_requested = Signal(str)
    hotkey_strip_changed = Signal(str)           # bottom | top | left | right | off
    select_region_clicked = Signal()
    translate_region_clicked = Signal()
    copy_requested = Signal(str)
    rediagnose_clicked = Signal()
    clear_region_clicked = Signal()
    ignore_region_clicked = Signal()
    clear_ignored_clicked = Signal()
    translation_mode_changed = Signal(str)       # online | fast | offline
    perf_report_clicked = Signal()
    perf_reset_clicked = Signal()
    fps_experiment_clicked = Signal()            # FPS deneyini başlat / durdur
    fps_guide_clicked = Signal()                 # "Nasıl yapılır?": FPS deneyinin resimli rehberi
    glossary_open_clicked = Signal()             # oyun sözlüğü penceresini aç (bkz. sozluk_penceresi.py)
    test_package_clicked = Signal()              # deneme paketi hazırla
    update_pick_clicked = Signal()               # güncelleme: indirilen zip'i seç
    update_apply_clicked = Signal()              # ... seçilen sürümü kur (program kapanıp yeniden açılır)
    update_cancel_clicked = Signal()             # ... vazgeç
    update_check_clicked = Signal()              # yeni sürüm var mı, GitHub'a bak
    update_download_clicked = Signal()           # ... bulunan sürümü indir

    def __init__(self, cfg):
        super().__init__(None)
        self.cfg = cfg
        self._entries: dict[int, str] = {}
        self._next_id = 1
        self.setWindowTitle(f"{edition.NAME} — Ayarlar")
        self.resize(820, 760)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        self.tabs = QTabWidget()
        root.addWidget(self.tabs)
        pages = {}
        self._tab_index = {}
        self._areas: dict = {}
        for key, title in TABS:
            page = QWidget()
            lay = QVBoxLayout(page)
            lay.setContentsMargins(18, 10, 18, 16)
            lay.setSpacing(4)
            self._tab_index[key] = self.tabs.count()
            if key == "log":                 # kendi kaydırma çubuğu var
                self.tabs.addTab(page, title)
            else:                            # sayfa ekrana sığmazsa kaydırılır (dikey yan ekran)
                area = QScrollArea()
                area.setWidgetResizable(True)
                area.setWidget(page)
                # ... aşağı doğru. Yana doğru kaydırma gerekmesin diye sayfadaki hiçbir satır pencereden geniş yer
                # istemez (yoksa sayfa pencereden geniş kalır, yazılar sağdan kesilir; bkz. duzen.py)
                self.tabs.addTab(area, title)
                self._areas[key] = area
            pages[key] = lay
        self.checks: dict[str, QCheckBox] = {}
        features = {path: (text, more[0] if more else "") for path, text, *more in FEATURES}

        def add_check(lay, path: str) -> None:
            text, tip = features[path]
            cb = QCheckBox(text)
            if tip:
                cb.setToolTip(tip)
            value = cfg.get(path)
            cb.setChecked(bool(True if value is None and path.startswith("translator.") else value))
            cb.toggled.connect(lambda value, p=path: self.feature_toggled.emit(p, bool(value)))
            duzen.let_shrink(cb)              # (uzun kutu yazısı sayfayı pencereden geniş yapmasın)
            lay.addWidget(cb)
            self.checks[path] = cb
            if path in FEATURE_HINTS:
                lay.addWidget(hint(FEATURE_HINTS[path], indent=True))

        def add_feature_sections(key: str) -> None:
            for title, paths in FEATURE_PLACES.get(key, ()):
                pages[key].addWidget(section(title))
                for path in paths:
                    add_check(pages[key], path)

        # ================= Çeviri =================
        lay = pages["translation"]
        lay.addWidget(section("Çeviri nereden gelsin?"))
        self.combo_translation = ModeChoice(MODE_HINTS)
        for value, title in TRANSLATION_MODES:
            self.combo_translation.addItem(title, value)
        self.select_translation_mode(str(cfg.get("translator.mode") or "online"))
        self.combo_translation.currentIndexChanged.connect(
            lambda _i: self.translation_mode_changed.emit(str(self.combo_translation.currentData())))
        lay.addWidget(self.combo_translation)
        add_check(lay, "translator.offline_use_online_cache")
        lay.addWidget(section("Oyun"))
        grid = QGridLayout()
        grid.addWidget(self._row_label("Oyundaki yazıların dili:"), 0, 0)
        self.combo_ocr = QComboBox()
        self.combo_ocr.currentIndexChanged.connect(self._on_ocr_changed)
        grid.addWidget(self.combo_ocr, 0, 1)
        grid.addWidget(self._row_label("Oyunun açık olduğu ekran:"), 1, 0)
        self.combo_screen = QComboBox()
        self.combo_screen.currentIndexChanged.connect(self._on_screen_changed)
        grid.addWidget(self.combo_screen, 1, 1)
        grid.setColumnStretch(1, 1)
        lay.addLayout(grid)
        add_feature_sections("translation")
        lay.addWidget(section("Yalnızca bir alanı çevir"))
        lay.addWidget(hint("Bütün ekran yerine yalnızca seçtiğiniz bölüm (örneğin altyazı satırı) izlenir."))
        buttons = duzen.FlowLayout()
        btn_select = QPushButton("Bir alan seç…")
        btn_select.clicked.connect(lambda: self.select_region_clicked.emit())
        btn_clear = QPushButton("Alanı kaldır")
        btn_clear.setToolTip("Seçili alanı kaldırır: yeniden bütün ekran izlenir.")
        btn_clear.clicked.connect(lambda: self.clear_region_clicked.emit())
        btn_translate = QPushButton("Şimdi çevir")
        btn_translate.setToolTip("Ekrandaki (seçiliyse yalnızca alandaki) yazıları bir kez çevirir.")
        btn_translate.clicked.connect(lambda: self.translate_region_clicked.emit())
        for btn in (btn_select, btn_clear, btn_translate):
            buttons.addWidget(btn)
        lay.addLayout(buttons)
        lay.addWidget(section("Okunmayacak yer"))
        lay.addWidget(hint("Discord, kanaldaki kişilerin adlarını oyunun üstünde gösteriyorsa program "
                           "onları da çevirir. En kolayı: Discord'un kullanıcı ayarlarından oyun içi katmanı (Overlay) kapatın. Kapatmak "
                           "istemiyorsanız listenin durduğu yeri seçin: program orayı hiç okumaz."))
        ignore_row = duzen.FlowLayout()
        btn_ignore = QPushButton("Okunmayacak yer seç…")
        btn_ignore.setToolTip("Oyun ekranında fareyle bir yer seçersiniz; oradaki yazılar okunmaz ve "
                              "çevrilmez. Birden çok yer seçebilirsiniz.")
        btn_ignore.clicked.connect(lambda: self.ignore_region_clicked.emit())
        self.btn_clear_ignored = QPushButton("Hepsini kaldır")
        self.btn_clear_ignored.setToolTip("Seçtiğiniz okunmayacak yerleri kaldırır: her yer yeniden okunur.")
        self.btn_clear_ignored.clicked.connect(lambda: self.clear_ignored_clicked.emit())
        for btn in (btn_ignore, self.btn_clear_ignored):
            ignore_row.addWidget(btn)
        lay.addLayout(ignore_row)
        self.lbl_ignored = hint("")
        lay.addWidget(self.lbl_ignored)
        self.set_ignored_count(len(ignored_regions(cfg)))
        lay.addWidget(section("Oyun sözlüğü"))
        add_check(lay, "translator.game_glossary")
        gloss_row = duzen.FlowLayout()
        btn_gloss = QPushButton("Sözlüğü düzenle")
        btn_gloss.setToolTip("Oyun sözlüğü penceresini açar. Her satırda iki kutu vardır: oyundaki İngilizce söz ve "
                             "Türkçe karşılığı; ortadaki düğme \"çevrilir\" ile \"çevrilmez\" arasında değişir. "
                             "Programla gelen satırlar da orada görünür, istenmeyen kapatılır.")
        btn_gloss.clicked.connect(lambda: self.glossary_open_clicked.emit())
        gloss_row.addWidget(btn_gloss)
        lay.addLayout(gloss_row)
        lay.addStretch(1)

        # ================= Görünüm =================
        lay = pages["look"]
        add_feature_sections("look")
        lay.addWidget(section("Bu pencere"))
        add_check(lay, "ui.mini_on_top")
        grid = QGridLayout()
        grid.addWidget(self._row_label("3 satırlık pencerenin yazı boyutu:"), 0, 0)
        self.combo_font = QComboBox()
        for pt in (11, 12, 13, 14, 15, 16, 18, 20, 22, 24, 28):
            self.combo_font.addItem(f"{pt} punto", pt)
        self._select_data(self.combo_font, int(cfg.get("ui.mini_font_pt", 15) or 15))
        self.combo_font.currentIndexChanged.connect(
            lambda _i: self.font_size_changed.emit(int(self.combo_font.currentData())))
        grid.addWidget(self.combo_font, 0, 1)
        grid.addWidget(self._row_label("Kısayol şeridinin yeri:"), 1, 0)
        self.combo_strip = QComboBox()
        for edge, title in STRIP_EDGES.items():
            self.combo_strip.addItem(title, edge)
        self._select_data(self.combo_strip, cfg.get("ui.hotkey_strip") or "bottom")
        self.combo_strip.currentIndexChanged.connect(
            lambda _i: self.hotkey_strip_changed.emit(str(self.combo_strip.currentData())))
        grid.addWidget(self.combo_strip, 1, 1)
        grid.setColumnStretch(1, 1)
        lay.addLayout(grid)
        lay.addStretch(1)

        # ================= Kısayollar =================
        lay = pages["keys"]
        lay.addWidget(section("Kısayollar (oyun içindeyken çalışır)"))
        grid = QGridLayout()
        self.hotkey_labels: dict[str, QLabel] = {}
        for i, (name, title) in enumerate(ACTIONS.items()):
            grid.addWidget(self._row_label(title), i, 0)
            value = QLabel()
            value.setStyleSheet("font-weight: bold; color: #8FDBFF;")
            grid.addWidget(value, i, 1)
            self.hotkey_labels[name] = value
            btn = QPushButton("Değiştir")
            btn.clicked.connect(lambda _c=False, n=name: self.hotkey_record_requested.emit(n))
            grid.addWidget(btn, i, 2)
            clear = QPushButton("Kaldır")
            clear.clicked.connect(lambda _c=False, n=name: self.hotkey_clear_requested.emit(n))
            grid.addWidget(clear, i, 3)
        grid.setColumnStretch(0, 1)
        self.update_hotkeys()
        lay.addLayout(grid)
        lay.addWidget(hint("Kısayol şeridinin pencerenin hangi kenarında duracağı Görünüm sekmesindedir."))
        lay.addStretch(1)

        # ================= Bilgisayar =================
        lay = pages["computer"]
        lay.addWidget(section("Durum"))
        self.status_labels: dict[str, tuple[QLabel, str]] = {}
        for key, title in STATUS_ROWS:
            label = QLabel()
            label.setTextFormat(Qt.TextFormat.RichText)
            label.setWordWrap(True)
            lay.addWidget(label)
            self.status_labels[key] = (label, title)
            self.set_status(key, "bekleniyor…", "info")
        lay.addWidget(section("Bilgisayarınız"))
        self.diag_label = QLabel("Tanılanıyor…")
        self.diag_label.setTextFormat(Qt.TextFormat.RichText)
        self.diag_label.setWordWrap(True)
        lay.addWidget(self.diag_label)
        cb_auto = QCheckBox("Donanım değişince en iyi ayarları kendiliğinden seç")
        cb_auto.setChecked(bool(cfg.get("tanilama.otomatik", True)))
        cb_auto.toggled.connect(lambda value: self.feature_toggled.emit("tanilama.otomatik", bool(value)))
        duzen.let_shrink(cb_auto)
        self.checks["tanilama.otomatik"] = cb_auto
        lay.addWidget(cb_auto)
        diag_row = duzen.FlowLayout()         # (sığmazsa düğme alt satıra iner)
        btn_diag = QPushButton("Yeniden tanıla")
        btn_diag.setToolTip("Donanımı yeniden tanılar ve en iyi ayarları uygular.")
        btn_diag.clicked.connect(lambda: self.rediagnose_clicked.emit())
        diag_row.addWidget(btn_diag)
        lay.addLayout(diag_row)
        add_feature_sections("computer")
        exp_row = duzen.FlowLayout()
        self.btn_experiment = QPushButton(self.EXPERIMENT_START)
        self.btn_experiment.setToolTip(
            "FPS deneyi: yaklaşık bir buçuk dakika boyunca çeviri penceresini öteki ekran yakalama "
            "yöntemleriyle birlikte dener ve oyunun penceresine saniyede kaç kare geldiğini sayar. Düğmeye bastıktan "
            "sonra oyuna dönün (oyun önde kalsın; öne gelmezse deney başlamaz) ve oyunun FPS sayacını telefonla çekin. "
            "Ölçüler günlüğe, oyun ekranının dört köşesinin (FPS sayacı birindedir) küçük görüntüleri 'tani' klasörüne "
            "yazılır. Yalnızca FPS'te sorun varsa gerekir.")
        self.btn_experiment.clicked.connect(lambda: self.fps_experiment_clicked.emit())
        exp_row.addWidget(self.btn_experiment)
        self.btn_experiment_help = QPushButton("Nasıl yapılır?")
        self.btn_experiment_help.setToolTip("FPS deneyinin dört adımlık, resimli anlatımı; oradan başlatabilirsiniz.")
        self.btn_experiment_help.clicked.connect(lambda: self.fps_guide_clicked.emit())
        exp_row.addWidget(self.btn_experiment_help)
        lay.addLayout(exp_row)
        lay.addWidget(section("Performans raporu"))
        lay.addWidget(hint("Programın işlemciyi, belleği ve ekran kartını ne kadar kullandığını, çevirilerin ne kadar "
                           "sürdüğünü ölçer. Oyunun FPS'ini ölçmez: onun için oyunun kendi sayacına bakın."))
        self.perf_label = QLabel("henüz ölçüm yok")
        self.perf_label.setWordWrap(True)
        lay.addWidget(self.perf_label)
        perf_row = duzen.FlowLayout()
        btn_report = QPushButton("Raporu aç")
        btn_report.setToolTip("Raporu şimdi yazar ve Not Defteri'nde açar (performans_raporu.txt).")
        btn_report.clicked.connect(lambda: self.perf_report_clicked.emit())
        btn_reset = QPushButton("Ölçümü sıfırla")
        btn_reset.setToolTip("Toplanan ölçümleri siler: yeni bir denemeye temiz başlamak için.")
        btn_reset.clicked.connect(lambda: self.perf_reset_clicked.emit())
        perf_row.addWidget(btn_report)
        perf_row.addWidget(btn_reset)
        lay.addLayout(perf_row)
        lay.addWidget(section("Deneme paketi"))
        lay.addWidget(hint("Bir denemeden sonra gönderilecek her şeyi (günlük, performans raporu, tanı kayıtları) "
                           "program klasöründe tek bir zip dosyasında toplar. Ayarlardaki şifre ve anahtarlar pakete "
                           "girmez; tanı kayıtları ekranda okunan yazıları ve o yerlerin küçük görüntülerini içerir."))
        pack_row = duzen.FlowLayout()
        self.btn_package = QPushButton(self.PACKAGE_START)
        self.btn_package.clicked.connect(lambda: self.test_package_clicked.emit())
        pack_row.addWidget(self.btn_package)
        lay.addLayout(pack_row)
        self.package_label = hint("")
        lay.addWidget(self.package_label)
        # Güncelleme programın içinden: zip'i klasöre çıkarmak, kur.bat çalıştırmak gerekmez
        lay.addWidget(section("Güncelleme"))
        # Kurulu sürüm ve programın
        # klasörü burada yazar.
        folder = str(APP_DIR).replace("\\", "\\\u200b").replace("/", "/\u200b")    # (uzun adres ters eğik çizgiden sarılsın)
        self.version_label = hint(f"Kurulu sürüm: {__version__} · klasör: {folder}")
        lay.addWidget(self.version_label)
        # Yeni sürüm GitHub'dan denetlenir ve indirilir (bkz. guncelle_ag.py). Adres tanımlı değilken (depo
        # henüz herkese açık değil) iki düğme ve kutu hiç konmaz; zip'i elle seçmek her durumda kalır.
        self.online_update = guncelle_ag.enabled()
        lay.addWidget(hint(UPDATE_HINT_ONLINE if self.online_update else UPDATE_HINT))
        add_check(lay, "guncelleme.ayarlari_koru")
        self.btn_update_check = QPushButton("Güncellemeyi denetle")
        self.btn_update_check.setToolTip("Yeni sürüm çıkmış mı diye programın GitHub sayfasına bakar. Hiçbir şey "
                                         "kendiliğinden kurulmaz.")
        self.btn_update_check.clicked.connect(lambda: self.update_check_clicked.emit())
        self.btn_update_download = QPushButton("Yeni sürümü indir")
        self.btn_update_download.setToolTip("Bulunan sürümü indirir ve denetler. Kurmak için ardından \"Şimdi "
                                            "güncelle\"ye basılır.")
        self.btn_update_download.clicked.connect(lambda: self.update_download_clicked.emit())
        self.btn_update_download.setVisible(False)
        self.btn_update_check.setVisible(self.online_update)
        add_check(lay, "guncelleme.otomatik")
        self.checks["guncelleme.otomatik"].setVisible(self.online_update)
        update_row = duzen.FlowLayout()
        update_row.addWidget(self.btn_update_check)
        update_row.addWidget(self.btn_update_download)
        self.btn_update = QPushButton("Güncelleme dosyası seç…")
        self.btn_update.setToolTip("İndirdiğiniz Versanda_v….zip dosyasını seçin (zip'i açmadan).")
        self.btn_update.clicked.connect(lambda: self.update_pick_clicked.emit())
        self.btn_update_apply = QPushButton("Şimdi güncelle")
        self.btn_update_apply.setToolTip("Program kapanır, dosyalar yenilenir, program yeniden açılır (birkaç saniye).")
        self.btn_update_apply.clicked.connect(lambda: self.update_apply_clicked.emit())
        self.btn_update_cancel = QPushButton("Vazgeç")
        self.btn_update_cancel.clicked.connect(lambda: self.update_cancel_clicked.emit())
        for btn in (self.btn_update, self.btn_update_apply, self.btn_update_cancel):
            update_row.addWidget(btn)
        lay.addLayout(update_row)
        self.update_label = hint("")
        lay.addWidget(self.update_label)
        self.set_update_offer("", False)
        lay.addStretch(1)

        # Kaydırılan sayfada fare tekerleği açılır listeyi değiştirmez, sayfayı kaydırır (listeyi açıp seçmek gerekir)
        self._wheel_guards = []
        for page, combos in (("translation", (self.combo_ocr, self.combo_screen)),
                             ("look", (self.combo_font, self.combo_strip))):
            guard = _WheelGuard(self._areas.get(page))
            self._wheel_guards.append(guard)
            for combo in combos:
                combo.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
                combo.installEventFilter(guard)
                duzen.let_combo_shrink(combo)     # uzun bir ekran ya da dil adı sayfayı pencereden geniş yapmasın

        # ================= Geçmiş =================
        lay = pages["log"]
        self.log_view = QTextBrowser()
        self.log_view.setOpenLinks(False)
        self.log_view.setOpenExternalLinks(False)
        self.log_view.anchorClicked.connect(self._on_anchor)
        self.log_view.document().setMaximumBlockCount(4000)
        lay.addWidget(self.log_view, 1)
        log_row = duzen.FlowLayout()
        btn_clear = QPushButton("Listeyi temizle")
        btn_clear.clicked.connect(lambda: self.clear_log())
        log_row.addWidget(btn_clear)
        lay.addLayout(log_row)

    # --- yardımcılar ----------------------------------------------------------------
    @staticmethod
    def _row_label(text: str) -> QLabel:
        """Satırın başındaki açıklama: yer varken tek satır; pencere daralınca alt satıra sarılır (sayfayı
        genişletmez)."""
        return duzen.WrapLabel(text)

    @staticmethod
    def _select_data(combo: QComboBox, data) -> None:
        idx = combo.findData(data)
        if idx >= 0:
            combo.blockSignals(True)
            combo.setCurrentIndex(idx)
            combo.blockSignals(False)

    def select_translation_mode(self, mode: str) -> None:
        """Seçeneklerde kipi işaretler. "Hızlı" olağan durumda yoktur (bkz. FAST_MODE): yalnızca ayar dosyasında o
        seçiliyse eklenir (seçili olan kip görünmezse pencere yanlış bilgi verir)."""
        combo = self.combo_translation
        mode = mode if mode in ("offline", "fast") else "online"
        if mode == "fast" and combo.findData("fast") < 0:
            combo.blockSignals(True)
            combo.insertItem(1, FAST_MODE[1], FAST_MODE[0])
            combo.blockSignals(False)
        combo.setToolTip("\n".join(MODE_TIPS[combo.itemData(i)] for i in range(combo.count())))
        self._select_data(combo, mode)

    def set_perf_summary(self, text: str) -> None:
        self.perf_label.setText(text)

    EXPERIMENT_START, EXPERIMENT_STOP = "FPS deneyi", "FPS deneyini durdur"

    def set_experiment_running(self, running: bool) -> None:
        self.btn_experiment.setText(self.EXPERIMENT_STOP if running else self.EXPERIMENT_START)

    PACKAGE_START, PACKAGE_BUSY = "Deneme paketi hazırla", "Hazırlanıyor…"

    def set_package_busy(self, busy: bool) -> None:
        self.btn_package.setEnabled(not busy)
        self.btn_package.setText(self.PACKAGE_BUSY if busy else self.PACKAGE_START)

    def set_package_status(self, text: str) -> None:
        self.package_label.setText(text)

    def set_ignored_count(self, count: int) -> None:
        self.lbl_ignored.setText(f"Okunmayan yer sayısı: {count}" if count else "Şu an her yer okunuyor.")
        self.btn_clear_ignored.setEnabled(count > 0)

    def set_update_offer(self, text: str, ready: bool) -> None:
        """Güncelleme bölümünün durumu: ready ise seçilen sürüm kurulmayı bekliyor ("Şimdi güncelle" / "Vazgeç")."""
        self.update_label.setText(text)
        self.btn_update_apply.setVisible(bool(ready))
        self.btn_update_cancel.setVisible(bool(ready))
        self.btn_update_apply.setEnabled(bool(ready))
        if ready:                                  # paket hazır: "indir" düğmesinin işi bitti
            self.btn_update_download.setVisible(False)

    def set_update_busy(self, busy: bool = True) -> None:
        for btn in (self.btn_update, self.btn_update_apply, self.btn_update_cancel, self.btn_update_check,
                    self.btn_update_download):
            btn.setEnabled(not busy)

    def set_update_release(self, text: str, found: bool) -> None:
        """GitHub'a bakmanın sonucu: found ise yeni sürüm bulundu ("Yeni sürümü indir" görünür)."""
        self.update_label.setText(text)
        self.btn_update_download.setVisible(bool(found) and self.online_update)
        self.btn_update_download.setEnabled(bool(found))
        self.btn_update_apply.setVisible(False)
        self.btn_update_cancel.setVisible(False)

    def set_update_progress(self, text: str) -> None:
        self.update_label.setText(text)

    def show_tab(self, key: str) -> None:
        self.tabs.setCurrentIndex(self._tab_index.get(TAB_ALIASES.get(key, key), 0))

    def _on_ocr_changed(self, _index: int) -> None:
        data = self.combo_ocr.currentData()
        if data:
            self.ocr_lang_changed.emit(str(data))

    def _on_screen_changed(self, index: int) -> None:
        if index >= 0:
            self.game_screen_changed.emit(int(self.combo_screen.currentData()))

    def _on_anchor(self, url) -> None:
        value = url.toString()
        if value.startswith("copy:"):
            try:
                text = self._entries.get(int(value.split(":", 1)[1]))
            except ValueError:
                text = None
            if text:
                self.copy_requested.emit(text)

    # --- dışarıdan çağrılanlar --------------------------------------------------------
    def set_status(self, key: str, text: str, level: str = "info") -> None:
        if key not in self.status_labels:
            return
        label, title = self.status_labels[key]
        color = LEVEL_COLOR.get(level, LEVEL_COLOR["info"])
        label.setText(f'<b>{html.escape(title)}:</b> <span style="color:{color};">{html.escape(text)}</span>')

    def set_checked(self, path: str, value: bool) -> None:
        cb = self.checks.get(path)
        if cb is not None:
            cb.blockSignals(True)
            cb.setChecked(bool(value))
            cb.blockSignals(False)

    def set_screens(self, names: list[str], current: int) -> None:
        self.combo_screen.blockSignals(True)
        self.combo_screen.clear()
        for i, name in enumerate(names):
            self.combo_screen.addItem(name, i)
        if 0 <= current < len(names):
            self.combo_screen.setCurrentIndex(current)
        self.combo_screen.blockSignals(False)

    def set_ocr_languages(self, installed: list[str], current: str) -> None:
        self.combo_ocr.blockSignals(True)
        self.combo_ocr.clear()
        wanted = self.cfg.get("ocr_language") or "en-US"
        # Çeviri dilindeki (Türkçe) okuyucu listede yok: oyun yazısını çevrileceği dilde okumanın anlamı yok
        target = str(self.cfg.get("incoming_target") or "tr").split("-")[0].lower()
        if str(wanted).split("-")[0].lower() == target:
            wanted = "en-US"
        tags = [t for t in installed if str(t).split("-")[0].lower() != target]
        if wanted not in tags:
            tags.insert(0, wanted)
        for tag in tags:
            label = langs.ocr_display_name(tag)
            if tag not in installed:
                label += " — paket yüklü değil"
            self.combo_ocr.addItem(label, tag)
        idx = self.combo_ocr.findData(wanted)
        if idx >= 0:
            self.combo_ocr.setCurrentIndex(idx)
        self.combo_ocr.blockSignals(False)

    def update_hotkeys(self) -> None:
        hk = self.cfg.get("hotkeys") or {}
        for name, label in self.hotkey_labels.items():
            label.setText(pretty_hotkey(hk.get(name)))

    def set_diagnosis(self, lines: list[str], notes: list[str]) -> None:
        """Tanılama sonucu (donanım) ve seçilen kurulumun açıklamaları."""
        parts = [html.escape(line) for line in lines]
        if notes:
            parts.append('<span style="color:#81c784;"><b>Seçilen kurulum:</b></span>')
            parts.extend(f'<span style="color:#cfd8dc;">• {html.escape(note)}</span>' for note in notes)
        self.diag_label.setText("<br>".join(parts))

    def add_entry(self, kind: str, lang_label: str, original: str, translation: str) -> None:
        tag, color = KIND_STYLE.get(kind, ("?", "#cccccc"))
        eid = self._next_id
        self._next_id += 1
        copy_text = translation or original
        if copy_text:
            self._entries[eid] = copy_text
            if len(self._entries) > 800:
                for old in sorted(self._entries)[:200]:
                    self._entries.pop(old, None)
        label = tag + (f" · {lang_label}" if lang_label else "")
        parts = [f'<span style="color:#777777;">{time.strftime("%H:%M:%S")}</span> '
                 f'<span style="color:{color}; font-weight:bold;">[{html.escape(label)}]</span>']
        if original and translation:
            parts.append(f'<span style="color:#9e9e9e;">{html.escape(original).replace(chr(10), "<br>")}</span>')
        if translation or original:
            text = html.escape(translation or original).replace("\n", "<br>")
            parts.append(f'<a href="copy:{eid}" style="color:#ffffff; text-decoration:none; font-size:large;">'
                         f'{text}</a>')
        self.log_view.append("<br>".join(parts) + "<br>")
        self.log_view.moveCursor(QTextCursor.MoveOperation.End)
        bar = self.log_view.verticalScrollBar()
        bar.setValue(bar.maximum())

    def clear_log(self) -> None:
        self.log_view.clear()
        self._entries.clear()

    def closeEvent(self, event) -> None:  # noqa: N802
        # Ayarlar penceresini kapatmak programı kapatmaz; yalnızca gizler.
        event.ignore()
        self.hide()
