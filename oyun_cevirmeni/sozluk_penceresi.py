"""Oyun sözlüğü penceresi: sözlüğe satır eklemek için metin dosyası değil, programın içinde bir pencere.

İki kutu yan yanadır: birinde İngilizcesi ("Relic"), ötekinde Türkçesi ("Kalıntı"); ortadaki düğme sözcüğün
çevrileceğini ya da çevrilmeyeceğini gösterir.

Her satır:   [ İngilizce ]  [ → çevrilir | ✕ çevrilmez ]  [ Türkçe ]  [ düğme ]
Ortadaki düğmeye basınca satır "çevrilir" (sabit karşılık) ile "çevrilmez" (ad: olduğu gibi kalır) arasında değişir;
"çevrilmez" iken Türkçe kutusu kapanır. "Çevrilir" satırının altında isteğe bağlı bir kutu daha vardır: çeviride
çıkınca düzeltilecek YANLIŞ karşılıklar ("Relic" cümlede "Yadigar" çıkıyorsa oraya "Yadigar" yazılır; program, çeviri
hizmetinin o sözü tek başına nasıl çevirdiğini kendisi öğrenir ama cümlede başka bir karşılık seçilmişse onu bilemez).

Üç bölüm: yeni satır (Ekle), kullanıcının satırları (kutuda değiştirilir, Kaldır) ve programla gelenler (işareti
kaldırılan kullanılmaz; "Değiştir" satırı yeni satır kutularına alır, eklenince kullanıcının satırı onun yerine geçer).
Her değişiklik HEMEN dosyaya yazılır (ayarlar penceresindeki kutular gibi: ayrıca "Kaydet" yok); okuyucu dosyanın
değiştiğini en çok iki saniyede görür (bkz. oyun_sozlugu.GameGlossary.refresh).

Dosya her işlemde diskten yeniden okunur (oyun_sozlugu.UserFile): pencere açıkken dosya elle değiştirilmişse o
değişiklik ezilmez; açıklama satırları ve tanınmayan satırlar korunur.

"Programın buldukları" bölümü: programın oyunlarda kendiliğinden bulduğu adlar (bkz. ad_bul.py), oyun
oyun. Her oyun TEK SATIRDIR, başında bir üçgen vardır; üçgene basınca o oyunun adları altında açılır, yeniden basınca
kapanır (böylece çok oyun olunca sözcükler karışmaz). Adlar pencerenin enine göre 2 ya da 3 sütun dizilir.
İşareti kaldırılan ad korunmaz; en üstteki kutu bulmayı tümden açıp kapatır. Pencere bu bilgiyi kendisine verilen
bir nesneden alır (names): enabled(), set_enabled(açık), listing(), current(), set_on(oyun, ad, açık)."""
from __future__ import annotations

import html

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (QCheckBox, QHBoxLayout, QLabel, QLineEdit, QPushButton, QScrollArea, QVBoxLayout,
                               QWidget)

from . import duzen, edition
from . import oyun_sozlugu as oz
from .gorunum import ScaledWindow, hint, repolish, section

TRANSLATE, KEEP = "→  çevrilir", "✕  çevrilmez"
CLOSED, OPEN = "►", "▼"            # oyun satırının başındaki üçgen: kapalı / açık
OK_COLOR, WARN_COLOR = "#81C784", "#FFB74D"


def describe(english: str, turkish: str | None) -> str:
    """Girdinin tek satırlık okunuşu (bildirimlerde ve programla gelenler listesinde)."""
    return f"{english}  →  {turkish}" if turkish is not None else f"{english}  ·  çevrilmez"


class EntryRow(QWidget):
    """Sözlüğün bir satırı: iki kutu, ortalarında "çevrilir / çevrilmez" düğmesi, sağda satırın düğmesi."""

    committed = Signal(object)      # kutulardan biri bırakıldı ya da ortadaki düğmeye basıldı (satırın kendisi)
    action = Signal(object)         # satırın düğmesine basıldı: yeni satırda "Ekle", ötekilerde "Kaldır"

    def __init__(self, entry=None, button: str = "Kaldır", live: bool = True):
        super().__init__()
        self.original = entry       # dosyadaki hâli (oz.Entry); yeni satırda None
        self._name = False
        self.english = QLineEdit()
        self.english.setPlaceholderText("İngilizce (oyunda yazdığı gibi)")
        self.mode = QPushButton(TRANSLATE)
        self.mode.setObjectName("kip")
        self.mode.setToolTip("Basınca değişir. Çevrilir: bu söz hep sağdaki karşılıkla çevrilir. Çevrilmez: bu ad "
                             "çeviride olduğu gibi kalır.")
        self.turkish = QLineEdit()
        self.button = QPushButton(button)
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(8)
        top.addWidget(self.english, 1)
        top.addWidget(self.mode, 0)
        top.addWidget(self.turkish, 1)
        top.addWidget(self.button, 0)
        self.avoid_label = hint("Çeviride şunlar çıkarsa düzelt:")
        self.avoid_label.setWordWrap(False)
        self.avoid = QLineEdit()
        self.avoid.setPlaceholderText("yanlış çıkan karşılıklar (isteğe bağlı; virgülle ayırın)")
        self.avoid.setToolTip("Bu söz bir cümlede başka bir karşılıkla çevriliyorsa o yanlış karşılığı buraya yazın "
                              "(örnek: Relic için \"Yadigar, Emanet\"). Boş bırakılabilir.")
        low = QHBoxLayout()
        low.setContentsMargins(0, 0, 0, 0)
        low.setSpacing(8)
        low.addWidget(self.avoid_label, 0)
        low.addWidget(self.avoid, 1)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 2, 0, 6)
        lay.setSpacing(4)
        lay.addLayout(top)
        lay.addLayout(low)
        if entry is not None:
            self.set_values(entry.english, entry.turkish, entry.avoid)
        else:
            self.set_name(False)
        self.mode.clicked.connect(lambda: self._flip())
        self.button.clicked.connect(lambda: self.action.emit(self))
        self._live = bool(live)
        for edit in (self.english, self.turkish, self.avoid):
            if live:        # var olan satır: kutu bırakılınca (Enter ya da başka yere tıklayınca) kaydedilir
                edit.editingFinished.connect(lambda: self.committed.emit(self))
            else:           # yeni satır: Enter, "Ekle"ye basmakla aynı
                edit.returnPressed.connect(lambda: self.action.emit(self))

    # --- durum -------------------------------------------------------------------------------------------------------
    def is_name(self) -> bool:
        return self._name

    def set_name(self, name: bool) -> None:
        """Satırı "çevrilmez" (ad) ya da "çevrilir" (terim) yapar: düğmenin yazısı, Türkçe kutusu, alt kutu."""
        self._name = bool(name)
        self.mode.setText(KEEP if self._name else TRANSLATE)
        self.mode.setProperty("ad", "true" if self._name else "false")
        repolish(self.mode)
        self.turkish.setEnabled(not self._name)
        self.turkish.setPlaceholderText("olduğu gibi kalır" if self._name else "Türkçe karşılığı")
        self.avoid.setVisible(not self._name)
        self.avoid_label.setVisible(not self._name)

    def _flip(self) -> None:
        self.set_name(not self._name)
        if self._live:
            self.committed.emit(self)

    def set_values(self, english: str, turkish: str | None, avoid=()) -> None:
        self.english.setText(english or "")
        self.turkish.setText(turkish or "")
        self.avoid.setText(", ".join(avoid or ()))
        self.set_name(turkish is None)

    def values(self) -> tuple[str, str | None, tuple[str, ...]]:
        """Kutulardaki yazı, dosyaya yazılacak biçimde: (İngilizce, Türkçe ya da None, yanlış karşılıklar)."""
        english = oz.clean_english(self.english.text())
        if self._name:
            return english, None, ()
        return english, oz.clean_turkish(self.turkish.text()), oz.clean_avoid(self.avoid.text())

    def clear(self) -> None:
        self.set_values("", "", ())

    def apply_scale(self, scale: float) -> None:
        """Pikselle verilen ölçüler ekranın ölçeğiyle büyür (yazı boyu biçim sayfasından gelir)."""
        self.mode.setMinimumWidth(int(round(128 * scale)))      # yazısı değişince düğmenin eni oynamasın
        for edit in (self.english, self.turkish):
            edit.setMinimumWidth(int(round(96 * scale)))


class GlossaryWindow(ScaledWindow):
    """Oyun sözlüğünü düzenleme penceresi (Ayarlar > Çeviri > "Sözlüğü düzenle")."""

    changed = Signal()              # dosya yazıldı (okuyucu kendisi de görür; denemeler ve günlük için)
    open_file_clicked = Signal()    # "Dosyayı aç": dosyanın kendisi Not Defteri'nde (toplu düzenleme)

    FOUND_COLUMN_W = 210    # "programın buldukları": bir ad sütununun en az eni (ekranın ölçeğiyle çarpılır)
    FOUND_COLUMNS = (2, 3)  # ... sütun sayısı en az, en çok (adlar küçültülmez: dar pencerede sütun azalır)

    def __init__(self, default_path: str | None, user_path: str, names=None):
        super().__init__(None)
        self.default_path, self.user_path = default_path, str(user_path)
        self.names = names                                       # programın bulduğu adlar; yoksa bölüm çizilmez
        self.auto_box: QCheckBox | None = None                   # "adları program kendisi bulsun"
        self.found: list[tuple[str, str, QCheckBox]] = []        # (oyun anahtarı, ad, kutu)
        self.games: list[tuple[str, QPushButton, QWidget]] = []  # (oyun anahtarı, üçgenli satır, adların kutusu)
        self._open_games: set[str] = set()                       # üçgeni açık olan oyunlar (pencere açıkken hatırlanır)
        self._game_text: dict[str, str] = {}                     # oyun satırının üçgensiz yazısı
        self._columns = self.FOUND_COLUMNS[1]                    # adların şu an dizildiği sütun sayısı
        self.setWindowTitle(f"{edition.NAME} — Oyun sözlüğü")
        self.rows: list[EntryRow] = []                           # kullanıcının satırları
        self.shipped: list[tuple[oz.Entry, QCheckBox, QPushButton | None]] = []   # programla gelenler
        self._dirty = False                                      # liste yeniden kurulmayı bekliyor
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(8)
        root.addWidget(hint("Oyundaki adlar çevrilmesin, terimler hep aynı çevrilsin diye. Ortadaki düğmeye basarak "
                            "\"çevrilir\" ile \"çevrilmez\" arasında seçin. Her değişiklik hemen kaydedilir; yeni "
                            "çevirilere birkaç saniyede yansır."))
        root.addWidget(section("Yeni satır"))
        self.new_row = EntryRow(None, "Ekle", live=False)
        self.new_row.action.connect(lambda _row: self.add())
        root.addWidget(self.new_row)
        self.message = QLabel("")
        self.message.setTextFormat(Qt.TextFormat.RichText)
        self.message.setWordWrap(True)
        root.addWidget(self.message)
        self.area = QScrollArea()
        self.area.setWidgetResizable(True)
        self.area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        root.addWidget(self.area, 1)
        foot = QHBoxLayout()
        self.btn_file = QPushButton("Dosyayı aç")
        self.btn_file.setToolTip("Satırlarınızın durduğu oyun_sozlugu.txt dosyasını Not Defteri'nde açar (çok sayıda "
                                 "satırı bir kerede yapıştırmak için). Kaydedince pencereyi kapatıp açın.")
        self.btn_file.clicked.connect(lambda: self.open_file_clicked.emit())
        self.btn_close = QPushButton("Kapat")
        self.btn_close.clicked.connect(lambda: self.close())
        foot.addWidget(self.btn_file)
        foot.addStretch(1)
        foot.addWidget(self.btn_close)
        root.addLayout(foot)
        self.resize(780, 760)
        self.reload()

    # --- dosya -------------------------------------------------------------------------------------------------------
    def _file(self) -> oz.UserFile:
        """Kullanıcının dosyası, DİSKTEN (pencere açıkken elle değiştirilmiş olabilir)."""
        return oz.UserFile(self.user_path)

    def _write(self, uf: oz.UserFile, done: str) -> bool:
        if not uf.save():
            self.say("Kaydedilemedi: oyun_sozlugu.txt dosyasına yazılamıyor (dosya başka bir programda açık ya da "
                     "klasör yazmaya kapalı olabilir).", warn=True)
            return False
        self.say(done)
        self.changed.emit()
        return True

    def say(self, text: str, warn: bool = False) -> None:
        color = WARN_COLOR if warn else OK_COLOR
        self.message.setText(f'<span style="color:{color};">{html.escape(text)}</span>' if text else "")

    # --- liste -------------------------------------------------------------------------------------------------------
    def reload(self) -> None:
        """Listeyi dosyalardan yeniden kurar."""
        self._dirty = False
        uf = self._file()
        mine = uf.entries()
        own = {e.english.lower() for e in mine}
        off = uf.disabled()
        scale = self._ui_scale or 1.0
        self.new_row.apply_scale(scale)
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 8, 0)
        lay.setSpacing(2)
        self.rows = []
        lay.addWidget(section(f"Sizin satırlarınız ({len(mine)})"))
        if not mine:
            lay.addWidget(hint("Henüz yok. Yukarıdaki kutulara yazıp \"Ekle\"ye basın."))
        for entry in mine:
            row = EntryRow(entry, "Kaldır", live=True)
            row.apply_scale(scale)
            row.committed.connect(self._commit)
            row.action.connect(self._remove)
            self.rows.append(row)
            lay.addWidget(row)
        self._add_found(lay)
        shipped = oz.shipped_entries(self.default_path)
        self.shipped = []
        if shipped:
            lay.addWidget(section(f"Programla gelenler ({len(shipped)})"))
            lay.addWidget(hint("İşaretini kaldırdığınız satır kullanılmaz: o söz her zamanki gibi çevrilir. Karşılığını "
                               "değiştirmek için \"Değiştir\"e basın; eklediğiniz satır onun yerine geçer."))
        for entry in shipped:
            line = QHBoxLayout()
            line.setContentsMargins(0, 0, 0, 0)
            line.setSpacing(8)
            cb = QCheckBox(describe(entry.english, entry.turkish))
            duzen.let_shrink(cb)
            mine_wins = entry.english.lower() in own
            cb.setChecked(not mine_wins and entry.english.lower() not in off)
            btn = None
            if mine_wins:
                cb.setEnabled(False)
                cb.setText(describe(entry.english, entry.turkish) + "   (sizin satırınız geçerli)")
            else:
                cb.toggled.connect(lambda on, e=entry: self._use_shipped(e, bool(on)))
                btn = QPushButton("Değiştir")
                btn.setObjectName("kucuk")
                btn.clicked.connect(lambda _c=False, e=entry: self._take(e))     # (clicked bir doğru/yanlış yollar)
            line.addWidget(cb, 1)
            if btn is not None:
                line.addWidget(btn, 0)
            lay.addLayout(line)
            self.shipped.append((entry, cb, btn))
        lay.addStretch(1)
        self.area.setWidget(box)

    def _add_found(self, lay) -> None:
        """"Programın buldukları": oyun oyun, her ad bir kutu (işaretliyse korunur)."""
        self.auto_box, self.found, self.games, self._game_text = None, [], [], {}
        names = self.names
        if names is None:
            return
        try:
            on, listing, current = bool(names.enabled()), list(names.listing()), names.current()
        except Exception:  # noqa: BLE001 — bölüm bir kolaylık: okunamazsa pencere yine açılır
            return
        total = sum(len(found) for _key, _title, found in listing)
        lay.addWidget(section(f"Programın buldukları ({total})"))
        self.auto_box = QCheckBox("Oyundaki uydurma adları program kendisi bulsun")
        self.auto_box.setChecked(on)
        self.auto_box.setToolTip("Bir cümlenin ortasında büyük harfle başlayan ve İngilizce sözcük olmayan sözcük "
                                 "(Mudtooth, Yaesha) üç ayrı yerde görülünce ad sayılır ve çevrilmez. Gündelik bir "
                                 "sözcük olan adları (Whispers) ve terimleri (Relic) program ayırt edemez: onları "
                                 "yukarıdan kendiniz ekleyin.")
        self.auto_box.toggled.connect(lambda value: self._set_auto(bool(value)))
        lay.addWidget(self.auto_box)
        if not on:
            lay.addWidget(hint("Kapalı: program ad aramıyor, daha önce buldukları da kullanılmıyor."))
            return
        if not listing:
            lay.addWidget(hint("Henüz bulunan ad yok. Canlı çeviri açıkken oyundaki konuşmalar çevrildikçe eklenir: bir "
                               "ad üç ayrı cümlede görülünce buraya gelir ve çevrilmez."))
            return
        lay.addWidget(hint("Bu adlar çevrilmez. Oyunun satırına basınca adları açılır; yanlış bulunanın işaretini "
                           "kaldırın: o söz her zamanki gibi çevrilir."))
        self._columns = columns = self.found_columns()
        for key, title, found in sorted(listing, key=lambda item: item[0] != current):     # çevrilen oyun en üstte
            opened = key in self._open_games
            self._game_text[key] = f"{title} · {len(found)} ad" + (" · şu an çevrilen oyun" if key == current else "")
            head = QPushButton(f"{OPEN if opened else CLOSED}  {self._game_text[key]}")
            head.setObjectName("oyun")
            head.setProperty("acik", "true" if opened else "false")
            head.setToolTip("Basınca bu oyunda bulunan adlar açılır; yeniden basınca kapanır.")
            head.clicked.connect(lambda _c=False, k=key: self.toggle_game(k))
            box = QWidget()
            inner = QVBoxLayout(box)
            inner.setContentsMargins(22, 2, 0, 6)
            inner.setSpacing(2)
            for at in range(0, len(found), columns):
                line = QHBoxLayout()
                line.setContentsMargins(0, 0, 0, 0)
                line.setSpacing(8)
                chunk = found[at:at + columns]
                for name, used in chunk:
                    cb = QCheckBox(name)
                    duzen.let_shrink(cb)
                    cb.setChecked(bool(used))
                    cb.toggled.connect(lambda value, k=key, n=name: self._use_found(k, n, bool(value)))
                    line.addWidget(cb, 1)
                    self.found.append((key, name, cb))
                for _ in range(columns - len(chunk)):
                    line.addWidget(QWidget(), 1)                 # (boş sütun: adlar üstteki satırlarla hizalı dursun)
                inner.addLayout(line)
            box.setVisible(opened)
            lay.addWidget(head)
            lay.addWidget(box)
            self.games.append((key, head, box))

    def found_columns(self) -> int:
        """Adların yan yana kaç sütun dizileceği: pencerenin enine göre 2 ya da 3 (adlar küçültülmez)."""
        low, high = self.FOUND_COLUMNS
        try:
            width = int(self.width())
        except Exception:  # noqa: BLE001
            return high
        return max(low, min(high, int(width / (self.FOUND_COLUMN_W * (self._ui_scale or 1.0)))))

    def toggle_game(self, key: str) -> None:
        """Oyun satırındaki üçgen: o oyunun adlarını açar ya da kapatır."""
        opened = key not in self._open_games
        if opened:
            self._open_games.add(key)
        else:
            self._open_games.discard(key)
        for game, head, box in self.games:
            if game == key:
                head.setText(f"{OPEN if opened else CLOSED}  {self._game_text.get(key, '')}")
                head.setProperty("acik", "true" if opened else "false")
                repolish(head)
                box.setVisible(opened)

    def _set_auto(self, on: bool) -> None:
        try:
            self.names.set_enabled(on)
        except Exception:  # noqa: BLE001
            self.say("Ayar kaydedilemedi.", warn=True)
            return
        self.say("Program artık oyundaki adları kendisi buluyor." if on else
                 "Program artık ad aramıyor; daha önce buldukları da kullanılmıyor.")
        self.changed.emit()
        self._later()

    def _use_found(self, key: str, name: str, on: bool) -> None:
        try:
            done = bool(self.names.set_on(key, name, on))
        except Exception:  # noqa: BLE001
            done = False
        if not done:
            self.say(f"\"{name}\" değiştirilemedi.", warn=True)
            return
        self.say((f"Yeniden korunuyor: {name} (çevrilmez)." if on else
                  f"Artık korunmuyor: {name}. Bu söz her zamanki gibi çevrilir."))
        self.changed.emit()

    def _later(self) -> None:
        """Listeyi, şu anki tıklamanın işi bittikten SONRA yeniden kurar (tıklanan düğme o listenin içinde: işi
        sürerken silinmesin)."""
        if not self._dirty:
            self._dirty = True
            QTimer.singleShot(0, self.reload)

    # --- işlemler ----------------------------------------------------------------------------------------------------
    def add(self) -> bool:
        """Yeni satır kutularındaki girdiyi ekler ("Ekle" ya da kutuda Enter)."""
        english, turkish, avoid = self.new_row.values()
        problem = oz.check_entry(english, turkish)
        if problem:
            self.say(problem, warn=True)
            return False
        uf = self._file()
        existed = uf.has(english)
        uf.set_entry(english, turkish, avoid)
        if not self._write(uf, ("Değiştirildi: " if existed else "Eklendi: ") + describe(english, turkish)):
            return False
        self.new_row.clear()
        self._later()
        return True

    def _commit(self, row: EntryRow) -> None:
        """Var olan satırın kutusu bırakıldı ya da ortadaki düğmesine basıldı: değiştiyse kaydedilir."""
        old = row.original
        english, turkish, avoid = row.values()
        if old is not None and (english, turkish, tuple(avoid)) == (old.english, old.turkish, tuple(old.avoid)):
            return
        problem = oz.check_entry(english, turkish)
        if problem:
            self.say(problem, warn=True)            # (kutudaki yazı durur: düzeltilince kaydedilir)
            return
        uf = self._file()
        renamed = old is not None and english.lower() != old.english.lower()
        if renamed and uf.has(english):
            self.say(f"\"{english}\" zaten listenizde: iki satır aynı sözü anlatamaz.", warn=True)
            return
        uf.set_entry(english, turkish, avoid, replace=old.english if old is not None else None)
        if not self._write(uf, "Kaydedildi: " + describe(english, turkish)):
            return
        row.original = oz.Entry(english, turkish, avoid)
        if renamed:
            self._later()                           # ("sizin satırınız geçerli" notları yenilensin)

    def _remove(self, row: EntryRow) -> None:
        old = row.original
        if old is None:
            return
        uf = self._file()
        uf.remove_entry(old.english)
        if not self._write(uf, f"Kaldırıldı: {describe(old.english, old.turkish)}. Geri almak için \"Ekle\"ye basın."):
            return
        self.new_row.set_values(old.english, old.turkish, old.avoid)     # yanlışlıkla silindiyse tek tıkla geri gelir
        self._later()

    def _use_shipped(self, entry: oz.Entry, on: bool) -> None:
        uf = self._file()
        uf.set_disabled(entry.english, not on)
        text = describe(entry.english, entry.turkish)
        self._write(uf, ("Yeniden kullanılıyor: " if on else "Artık kullanılmıyor: ") + text)

    def _take(self, entry: oz.Entry) -> None:
        """Programla gelen satırı yeni satır kutularına alır: değiştirilip eklenince onun yerine geçer."""
        self.new_row.set_values(entry.english, entry.turkish, entry.avoid)
        self.say(f"\"{entry.english}\" yukarıdaki kutulara alındı: değiştirip \"Ekle\"ye basın.")
        try:
            self.new_row.turkish.setFocus()
        except Exception:
            pass

    # --- pencere -----------------------------------------------------------------------------------------------------
    MIN_WIDTH = 500         # iki kutu, ortadaki düğme ve satırın düğmesi yan yana sığsın (ekranın ölçeğiyle çarpılır)

    def resizeEvent(self, event) -> None:  # noqa: N802
        """Pencerenin eni değişince adların sütun sayısı yeniden hesaplanır (dar pencerede 2, geniş pencerede 3)."""
        parent = getattr(super(), "resizeEvent", None)
        if callable(parent):
            parent(event)
        if self.games and self.found_columns() != self._columns:
            self._later()

    def scale_changed(self, scale: float) -> None:
        self.setMinimumWidth(int(round(self.MIN_WIDTH * scale)))
        self.new_row.apply_scale(scale)
        for row in self.rows:
            row.apply_scale(scale)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self.reload()                               # (kapalıyken dosya elle değiştirilmiş olabilir)
