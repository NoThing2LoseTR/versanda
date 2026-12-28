"""Görünüm: renkler, biçim sayfası ve yazıları durduğu ekranın ölçeğine göre boyutlanan pencere.

Önceden yazılar "punto" ile veriliyordu. Qt'nin kendi ölçeklemesi kapalı olduğu için (çeviri şeritleri oyunun
pikselleriyle hizalansın diye; bkz. app.py) punto, bileşenin türüne göre başka başka ekranın ölçeğiyle piksele
çevriliyordu: biçimli (HTML) etiketler ana ekranın (%150), kutular ve düğmeler pencerenin durduğu yan ekranın (%100)
ölçeğiyle. Sonuç: aynı pencerede etiketler ~20, kutular ve düğmeler ~13 piksel.

Artık bütün ölçüler PİKSELDİR ve pencerenin o an durduğu ekranın ölçeğiyle çarpılır (ScaledWindow): aynı penceredeki
yazıların hepsi aynı boydadır; pencere başka ölçekli ekrana taşınınca hepsi birlikte uyar."""
from __future__ import annotations

from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QLabel, QWidget

BASE_PX = 15            # bütün yazıların boyu (ekranın ölçeği %100 iken, piksel)
C_WINDOW, C_PANEL, C_LIST, C_LINE = "#202124", "#25272B", "#16171A", "#3A3D44"
C_TEXT, C_MUTED, C_ACCENT, C_BUTTON, C_BUTTON_LINE = "#E8EAED", "#A9B4BE", "#4FC3F7", "#2B2D33", "#4A4E57"


def build_style(scale: float = 1.0) -> str:
    """Pencerenin biçim sayfası. Bütün ölçüler pikseldir ve ekranın ölçeğiyle (scale: 1.0 = %100) çarpılır: aynı
    penceredeki yazıların hepsi aynı boyda olur, pencere başka ölçekli ekrana taşınınca birlikte büyür/küçülür."""
    def px(n: float) -> int:
        return max(1, int(round(n * scale)))

    image = tick_image(px(16))
    tick = f'image: url("{image}");' if image else ""
    return (
        f"QWidget {{ font-size: {px(BASE_PX)}px; }}"
        f"QToolTip {{ font-size: {px(BASE_PX - 1)}px; color: {C_TEXT}; background-color: {C_BUTTON}; "
        f"border: 1px solid {C_BUTTON_LINE}; padding: {px(4)}px; }}"
        f"QLabel#bolum {{ font-size: {px(12)}px; font-weight: bold; color: {C_MUTED}; padding-top: {px(8)}px; }}"
        f"QLabel#ipucu {{ font-size: {px(13)}px; color: {C_MUTED}; }}"
        f"QLabel#durum {{ font-size: {px(17)}px; font-weight: bold; }}"
        f"QLabel#altdurum {{ font-size: {px(13)}px; color: {C_MUTED}; }}"
        f"QPushButton {{ padding: {px(7)}px {px(14)}px; border-radius: {px(8)}px; border: 1px solid {C_BUTTON_LINE}; "
        f"background-color: {C_BUTTON}; color: {C_TEXT}; min-height: {px(20)}px; }}"
        "QPushButton:hover { border-color: #6B7280; }"
        "QPushButton:pressed { background-color: #33363D; }"
        "QPushButton:disabled { color: #7A828A; }"
        "QPushButton#canli[acik=\"true\"] { border-color: #5E9E62; background-color: #1F3322; color: #B9E4BB; "
        "font-weight: bold; }"
        f"QComboBox {{ padding: {px(6)}px {px(10)}px; border-radius: {px(8)}px; border: 1px solid {C_BUTTON_LINE}; "
        f"background-color: {C_BUTTON}; min-height: {px(20)}px; }}"
        f"QCheckBox, QRadioButton {{ spacing: {px(10)}px; padding: {px(5)}px 0px; }}"
        # İşaret kutuları: boşken çerçeveli koyu kutu, işaretliyken mavi kutu ve içinde tik (Qt'nin kendi çizdiği kutu
        # koyu zeminde seçilmiyordu ve ekranın ölçeğiyle büyümüyordu)
        f"QCheckBox::indicator {{ width: {px(16)}px; height: {px(16)}px; border: {px(1)}px solid #7A828A; "
        f"border-radius: {px(4)}px; background-color: {C_LIST}; }}"
        f"QCheckBox::indicator:hover {{ border-color: {C_ACCENT}; }}"
        f"QCheckBox::indicator:checked {{ border-color: {C_ACCENT}; background-color: {C_ACCENT}; {tick} }}"
        f"QRadioButton::indicator {{ width: {px(16)}px; height: {px(16)}px; border: {px(1)}px solid #7A828A; "
        f"border-radius: {px(9)}px; background-color: {C_LIST}; }}"
        f"QRadioButton::indicator:checked {{ border: {px(5)}px solid {C_ACCENT}; background-color: #FFFFFF; "
        f"width: {px(8)}px; height: {px(8)}px; }}"
        f"QTabWidget::pane {{ border: none; border-top: 1px solid {C_LINE}; }}"
        f"QTabBar::tab {{ padding: {px(10)}px {px(16)}px; border: none; border-bottom: {px(3)}px solid transparent; "
        "color: #B8C0C8; background: transparent; }"
        f"QTabBar::tab:selected {{ color: #FFFFFF; border-bottom: {px(3)}px solid {C_ACCENT}; font-weight: bold; }}"
        f"QWidget#kart {{ border: 1px solid {C_BUTTON_LINE}; border-radius: {px(8)}px; background-color: {C_BUTTON}; }}"
        f"QWidget#kart[secili=\"true\"] {{ border-color: {C_ACCENT}; background-color: #1B3A4B; }}"
        "QWidget#kart QLabel, QWidget#kart QRadioButton { border: none; background: transparent; }"
        f"QTextBrowser {{ border: 1px solid #2E3138; border-radius: {px(8)}px; background-color: {C_LIST}; }}"
        "QScrollArea { border: none; }"
        # Yazı kutuları (sözlük penceresi): düğmelerle aynı boyda, koyu zeminde çerçeveli kutu
        f"QLineEdit {{ padding: {px(6)}px {px(10)}px; border-radius: {px(8)}px; border: 1px solid {C_BUTTON_LINE}; "
        f"background-color: {C_LIST}; color: {C_TEXT}; min-height: {px(20)}px; }}"
        f"QLineEdit:focus {{ border-color: {C_ACCENT}; }}"
        f"QLineEdit:disabled {{ color: #7A828A; background-color: {C_PANEL}; border-color: #33363D; }}"
        # Sözlük satırının ortasındaki düğme: "çevrilir" mavi, "çevrilmez" sarı
        f"QPushButton#kip {{ font-weight: bold; padding: {px(6)}px {px(10)}px; }}"
        "QPushButton#kip[ad=\"false\"] { border-color: #3F8FB5; background-color: #1B3A4B; color: #8FDBFF; }"
        f"QLabel#adim {{ color: {C_TEXT}; font-weight: bold; }}"      # rehber pencerelerinde adım başlığı
        "QPushButton#kip[ad=\"true\"] { border-color: #A8853A; background-color: #3A3020; color: #FFD27F; }"
        f"QPushButton#kucuk {{ padding: {px(3)}px {px(10)}px; min-height: {px(16)}px; font-size: {px(13)}px; }}"
        # Sözlük penceresi > "Programın buldukları": oyunun üçgenli satırı (basınca adları açılır)
        f"QPushButton#oyun {{ text-align: left; padding: {px(6)}px {px(10)}px; font-weight: bold; }}"
        f"QPushButton#oyun[acik=\"true\"] {{ border-color: {C_ACCENT}; background-color: #1B3A4B; }}"
    )


_TICKS: dict[int, str] = {}


def tick_image(size: int) -> str:
    """İşaretli kutunun içindeki tik: verilen boyda küçük bir resim dosyası (geçici klasörde, bir kez çizilir).
    Çizilemezse boş dize (kutu yalnızca maviye boyanır)."""
    size = max(8, int(size))
    if size in _TICKS:
        return _TICKS[size]
    path = ""
    try:
        import os
        import tempfile

        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtGui import QPainter, QPen, QPixmap, QPolygonF

        folder = os.path.join(tempfile.gettempdir(), "oyun_cevirmeni_gorunum")
        os.makedirs(folder, exist_ok=True)
        target = os.path.join(folder, f"tik_{size}.png")
        if not os.path.isfile(target):
            pix = QPixmap(size, size)
            pix.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pix)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            pen = QPen(QColor("#0B2A3A"))
            pen.setWidthF(max(1.6, size / 7.0))
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.drawPolyline(QPolygonF([QPointF(size * 0.22, size * 0.52), QPointF(size * 0.43, size * 0.72),
                                            QPointF(size * 0.78, size * 0.30)]))
            painter.end()
            if not pix.save(target, "PNG"):
                target = ""
        path = target.replace("\\", "/") if target and os.path.isfile(target) else ""
    except Exception:                              # (resim yardımcıdır: olmazsa kutu yine çalışır)
        path = ""
    _TICKS[size] = path
    return path


def ui_scale(widget) -> float:
    """Pencerenin durduğu ekranın ölçeği (1.0 = %100; Windows'ta "ölçek ve düzen" ayarı). Öğrenilemezse 1.0."""
    try:
        dpi = float(widget.screen().logicalDotsPerInch())
    except Exception:
        return 1.0
    return max(1.0, min(3.0, round(dpi / 96.0 * 4) / 4)) if dpi > 0 else 1.0


class ScaledWindow(QWidget):
    """Yazıları, durduğu ekranın ölçeğine göre boyutlanan pencere (bkz. build_style). Qt'nin kendi ölçeklemesi
    kapalıdır (çeviri şeritleri oyunun pikselleriyle hizalansın diye; bkz. app.py): ölçeği %150 olan ana ekranla %100
    olan yan ekran arasında taşınan pencerenin yazıları kendiliğinden uyum sağlamaz."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._ui_scale = 0.0
        self._scale_hooked = False

    def apply_scale(self) -> None:
        scale = ui_scale(self)
        if scale != self._ui_scale:
            self._ui_scale = scale
            self.setStyleSheet(build_style(scale))
            self.scale_changed(scale)

    def scale_changed(self, scale: float) -> None:
        """Ölçek değişince (alt sınıf, pikselle verdiği öteki ölçüleri burada yeniler)."""

    def showEvent(self, event) -> None:  # noqa: N802
        self.apply_scale()
        if not self._scale_hooked:
            try:
                self.windowHandle().screenChanged.connect(lambda _screen: self.apply_scale())
                self._scale_hooked = True
            except Exception:                      # (pencerenin tutamacı yok: ölçek gösterildiği andakiyle kalır)
                pass
        try:
            super().showEvent(event)
        except Exception:
            pass


def repolish(widget) -> None:
    """Bir özelliği (setProperty) değişen bileşenin biçimini yeniler."""
    try:
        style = widget.style()
        style.unpolish(widget)
        style.polish(widget)
    except Exception:
        pass


def apply_dark_theme(app) -> None:
    app.setStyle("Fusion")
    pal = QPalette()
    pal.setColor(QPalette.ColorRole.Window, QColor(C_WINDOW))
    pal.setColor(QPalette.ColorRole.WindowText, QColor(C_TEXT))
    pal.setColor(QPalette.ColorRole.Base, QColor(C_LIST))
    pal.setColor(QPalette.ColorRole.AlternateBase, QColor(40, 41, 45))
    pal.setColor(QPalette.ColorRole.Text, QColor(C_TEXT))
    pal.setColor(QPalette.ColorRole.Button, QColor(C_BUTTON))
    pal.setColor(QPalette.ColorRole.ButtonText, QColor(C_TEXT))
    pal.setColor(QPalette.ColorRole.Highlight, QColor(41, 121, 255))
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor(255, 255, 255))
    pal.setColor(QPalette.ColorRole.ToolTipBase, QColor(C_BUTTON))
    pal.setColor(QPalette.ColorRole.ToolTipText, QColor(C_TEXT))
    pal.setColor(QPalette.ColorRole.Link, QColor("#8FDBFF"))
    app.setPalette(pal)
    font = QFont("Segoe UI")
    font.setPixelSize(BASE_PX)
    app.setFont(font)
    app.setStyleSheet(build_style(1.0))           # (her pencere kendi ekranının ölçeğiyle yeniden biçimlenir)


def section(title: str) -> QLabel:
    """Bölüm başlığı (küçük, BÜYÜK HARFLİ, soluk)."""
    label = QLabel(title.replace("i", "İ").replace("ı", "I").upper())
    label.setObjectName("bolum")
    return label


def hint(text: str, indent: bool = False) -> QLabel:
    """Bir kutunun ya da bölümün altındaki soluk açıklama (satırın enine göre sarılır)."""
    label = QLabel(text)
    label.setWordWrap(True)
    label.setObjectName("ipucu")
    if indent:
        label.setContentsMargins(28, 0, 0, 4)
    return label
