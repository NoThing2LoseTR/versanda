"""Ayarlar penceresinin yerleşim yardımcıları: sığmayan bileşeni alt satıra alan düzen, daralabilen onay
kutusu ve açılır liste, yer daralınca sarılan açıklama.

Görülen sorun (862x832 pencere): Genel sekmesinde yazılar sağa doğru pencerenin dışına
taşıyor, altta yatay kaydırma çubuğu çıkıyordu. Nedeni iki katlı:

  1) Sayfa, içindeki en geniş satırdan (onay kutusu + "Yeniden tanıla…" düğmesi) dar olamıyordu; pencere ondan
     dar olunca sayfa pencereden geniş kalıyor, sarılan yazılar da o geniş sayfaya göre sarılıyordu.
  2) O satır olması gerekenden 1,5 kat geniş yer istiyordu: Qt'nin ölçeklemesi kapalıyken (bkz. app.py) bileşenler
     yazı ölçülerini KURULDUKLARI andaki ekrana (ana ekran, %150) göre saklıyor; pencere dikey yan ekrana (%100)
     taşınınca yazı o ekrana göre çiziliyor ama boyutlar eski ölçüyle hesaplanmaya devam ediyor.

Çare (1)'dedir: hiçbir satır sayfayı genişletmez. Yan yana duran düğmeler sığmayınca alt satıra iner (FlowLayout),
onay kutuları ve açılır listeler yazılarından dar olabilir, satır başındaki açıklamalar sarılır. Sayfanın en az eni
böylece 961 pikselden 400'ün altına indi (ölçekleri %150/%100 olan iki ekranda; tek ölçekte 300'ün altına):
pencere ondan genişken yatay kaydırma çubuğu çıkmaz, yazılar pencerenin enine göre alt satıra geçer. (Sayfayı her ende pencereye
eşitlemek, yani en az enini yok saymak denendi: pencere en az enden darken sarılan yazılar ALTTAN kesiliyordu;
o durumda yatay kaydırmak daha iyi.) (2)'ye dokunulmadı: ölçüler yenilenince (yazı tipi bir an değiştirilip geri
konarak yapılabiliyor) onay kutuları, düğmeler ve sekmeler küçülüyor, biçimli (HTML) etiketler ise Qt'de hep ana
ekranın ölçüsüyle çizildiği için iri kalıyor; kullanıcının alıştığı görünüm değişmesin diye bırakıldı.

Gerçek Qt ile (ekransız, ölçekleri farklı iki ekranlı düzende) denendi."""
from __future__ import annotations

from PySide6.QtCore import QPoint, QRect, QSize, Qt
from PySide6.QtWidgets import QComboBox, QLabel, QLayout, QSizePolicy

GAP = 6                     # yan yana ve alt alta bileşenler arasındaki boşluk (piksel)
ROW_MIN = 160               # satır düzeni en az bu kadar en ister (daha geniş bileşen o ene daraltılır)
COMBO_MIN_CHARS = 10        # açılır liste en az bu kadar harflik yer ister (seçili yazı sığmazsa kısaltılır)


def flow_place(sizes: list[tuple[int, int]], width: int, gap: int = GAP) -> tuple[list[tuple[int, int, int, int]], int]:
    """Bileşenleri (en, boy) soldan sağa dizer; satıra sığmayan alt satıra geçer. Satırdan geniş bileşen satırın
    enine daraltılır (pencereden dışarı taşmaz). Aynı satırdakiler dikeyde ortalanır.
    Döner: ([(x, y, en, boy), …] verilen sırayla, toplam yükseklik)."""
    width = max(1, int(width))
    rows: list[list[tuple[int, int, int]]] = []          # satır → [(x, en, boy)]
    x = 0
    for w, h in sizes:
        w, h = max(0, min(int(w), width)), max(0, int(h))
        if not rows or (x > 0 and x + w > width):
            rows.append([])
            x = 0
        rows[-1].append((x, w, h))
        x += w + gap
    out: list[tuple[int, int, int, int]] = []
    y = 0
    for i, row in enumerate(rows):
        tall = max(h for _x, _w, h in row)
        out.extend((x, y + (tall - h) // 2, w, h) for x, w, h in row)
        y += tall + (gap if i < len(rows) - 1 else 0)
    return out, y


class FlowLayout(QLayout):
    """Bileşenleri yan yana dizer; satıra sığmayan alt satıra geçer (bkz. flow_place). Düğme satırları için: pencere
    daralınca düğmeler kesilmez ya da sayfayı genişletmez, alt satıra iner."""

    def __init__(self, parent=None, gap: int = GAP):
        super().__init__(parent)
        self._items: list = []
        self._gap = int(gap)
        self.setContentsMargins(0, 0, 0, 0)

    # --- QLayout'un istediği işlevler ---
    def addItem(self, item) -> None:  # noqa: N802
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int):  # noqa: N802
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int):  # noqa: N802
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self):  # noqa: N802
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        left, top, right, bottom = self._margins()
        _places, height = flow_place(self._sizes(), width - left - right, self._gap)
        return height + top + bottom

    def setGeometry(self, rect) -> None:  # noqa: N802
        super().setGeometry(rect)
        left, top, right, _bottom = self._margins()
        places, _height = flow_place(self._sizes(), rect.width() - left - right, self._gap)
        for item, (x, y, w, h) in zip(self._items, places):
            item.setGeometry(QRect(QPoint(rect.x() + left + x, rect.y() + top + y), QSize(w, h)))

    def sizeHint(self) -> QSize:  # noqa: N802
        """Hepsi tek satırda."""
        sizes = self._sizes()
        left, top, right, bottom = self._margins()
        wide = sum(w for w, _h in sizes) + self._gap * max(0, len(sizes) - 1)
        return QSize(wide + left + right, max((h for _w, h in sizes), default=0) + top + bottom)

    def minimumSize(self) -> QSize:  # noqa: N802
        """Her bileşen kendi satırında: en geniş bileşenin eni kadar, ama en çok ROW_MIN (daha dar yerde geniş
        bileşen satırın enine daraltılır; sayfa onun yüzünden pencereden geniş yer istemez)."""
        left, top, right, bottom = self._margins()
        wide = tall = 0
        for item in self._items:
            size = item.minimumSize()
            wide, tall = max(wide, size.width()), max(tall, size.height())
        return QSize(min(wide, ROW_MIN) + left + right, tall + top + bottom)

    # --- yardımcılar ---
    def _margins(self) -> tuple[int, int, int, int]:
        m = self.contentsMargins()
        return m.left(), m.top(), m.right(), m.bottom()

    def _sizes(self) -> list[tuple[int, int]]:
        out = []
        for item in self._items:
            size = item.sizeHint()
            out.append((size.width(), size.height()))
        return out


class WrapLabel(QLabel):
    """Yer varken TEK satır duran, yer daralınca alt satıra sarılan düz yazılı etiket (satır başındaki açıklamalar).

    Sarılabilen bir QLabel "istediği en" olarak yazısının tamamını değil, yazıyı birkaç satıra bölen bir eni
    bildirir; ızgarada yanındaki açılır liste genişledikçe açıklama yer varken de iki satıra bölünüyordu ("Oyunun
    açık olduğu / ekran:"). Burada istenen en yazının tek satırlık enidir; en az en yine en uzun sözcük kadardır,
    yani sayfa daralınca açıklama sarılır ve sayfayı genişletmez."""

    def __init__(self, text: str = ""):
        super().__init__(text)
        self.setWordWrap(True)

    def sizeHint(self) -> QSize:  # noqa: N802
        hint = super().sizeHint()
        margins = self.contentsMargins()
        wide = (self.fontMetrics().horizontalAdvance(self.text()) + 2 * self.margin()
                + margins.left() + margins.right() + 2)
        if wide <= hint.width():
            return hint
        return QSize(wide, max(self.heightForWidth(wide), 0) or hint.height())


def let_shrink(widget) -> None:
    """Bileşen, yazısının tamamı kadar yer İSTEMEZ (alt alta dizilen onay kutuları): satırın enini doldurur, satır
    yazıdan darsa yazı sağdan kesilir ama sayfa genişlemez."""
    policy = widget.sizePolicy()
    policy.setHorizontalPolicy(QSizePolicy.Policy.Ignored)
    widget.setSizePolicy(policy)


def let_combo_shrink(combo, chars: int = COMBO_MIN_CHARS) -> None:
    """Açılır liste, en uzun seçeneği kadar yer İSTEMEZ (uzun bir ekran ya da dil adı sayfayı genişletmesin): en az
    `chars` harflik yer ister, satırda yer varsa yine genişler; açılan liste seçenekleri tam gösterir."""
    combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    combo.setMinimumContentsLength(int(chars))


