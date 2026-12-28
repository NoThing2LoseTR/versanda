""""FPS deneyi nasıl yapılır?" — düğmenin yanındaki kısa, resimli rehber.

FPS deneyinin nasıl yapılacağını anlatan kısa rehber; düğmenin yanında durur. Deney en çok şu yüzden sayılmaz:
düğmeye bastıktan sonra oyuna dönülmez, önde bu programın
penceresi kalır (bkz. deney.py: "UYARI: oyun önde değil"). Rehber dört adımdır; her adımın küçük bir çizimi vardır
(resim dosyası yok: çizimler QPainter ile yapılır, pencere her ekran ölçeğinde keskin kalır). Sondaki "Başlat" düğmesi
deneyi doğrudan başlatır."""
from __future__ import annotations

from PySide6.QtCore import QRect, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QScrollArea, QVBoxLayout, QWidget

from . import edition
from .gorunum import C_ACCENT, C_LIST, C_MUTED, C_TEXT, ScaledWindow, hint

# (çizim, başlık, açıklama)
STEPS = (
    ("sayac", "Oyunu açın, sakin bir yerde durun",
     "Oyunun FPS sayacı açık olsun (oyunun ya da Steam'in sayacı). Karakter dursun, sayı oynamasın."),
    ("tikla", "\"Başlat\"a basın ve hemen oyuna dönün",
     "10 saniyeniz var; ekranda geri sayar. Oyuna geçip oyunun içine bir kez tıklayın: önde OYUN olmalı, bu "
     "pencere değil. Yoksa deney başlamaz."),
    ("bekle", "Bir buçuk dakika hiçbir şeye dokunmayın",
     "Fareyi ve klavyeyi bırakın, başka pencereye geçmeyin. Ekran birkaç kez kısa süre boşalır: bilerek. "
     "İsterseniz FPS sayacını telefonla çekin."),
    ("paket", "\"FPS deneyi bitti\" yazınca paketi gönderin",
     "Ayarlar > Bilgisayar'daki \"Deneme paketi hazırla\"ya basın ve çıkan tek zip dosyasını gönderin. Ölçümler "
     "onun içindedir."),
)
C_WARN = "#FFD27F"
PICTURE_W, PICTURE_H = 132, 84          # çizimin boyu (ekran ölçeği %100 iken)


class StepPicture(QWidget):
    """Bir adımın küçük çizimi."""

    def __init__(self, kind: str, parent=None):
        super().__init__(parent)
        self.kind = kind
        self._scale = 1.0
        self.set_scale(1.0)

    def set_scale(self, scale: float) -> None:
        self._scale = max(0.5, float(scale))
        self.setFixedSize(int(round(PICTURE_W * self._scale)), int(round(PICTURE_H * self._scale)))

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt adı)
        p = QPainter(self)
        try:
            self.draw(p)
        finally:
            p.end()

    # --- çizim yardımcıları (ölçüler %100'e göre verilir) ---
    def _v(self, value: float) -> int:
        return int(round(value * self._scale))

    def _pen(self, p, color: str, width: float = 2.0) -> None:
        pen = QPen(QColor(color))
        pen.setWidth(max(1, self._v(width)))
        p.setPen(pen)

    def _text(self, p, x, y, w, h, text: str, color: str, px: float, bold: bool = True) -> None:
        font = QFont()
        font.setPixelSize(max(6, self._v(px)))
        font.setBold(bold)
        p.setFont(font)
        self._pen(p, color, 1)
        p.drawText(QRect(self._v(x), self._v(y), self._v(w), self._v(h)), int(Qt.AlignmentFlag.AlignCenter), text)

    def _monitor(self, p) -> None:
        """Ekran: çerçeve ve ayak."""
        self._pen(p, C_MUTED, 2)
        p.setBrush(QColor(C_LIST))
        p.drawRoundedRect(self._v(10), self._v(6), self._v(112), self._v(60), self._v(5), self._v(5))
        p.drawLine(self._v(66), self._v(66), self._v(66), self._v(74))
        p.drawLine(self._v(48), self._v(76), self._v(84), self._v(76))

    def draw(self, p) -> None:
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        getattr(self, "_draw_" + self.kind)(p)

    def _draw_sayac(self, p) -> None:
        self._monitor(p)
        self._pen(p, C_ACCENT, 2)                              # köşedeki FPS sayacı
        p.setBrush(QColor("#1B3A4B"))
        p.drawRoundedRect(self._v(84), self._v(11), self._v(33), self._v(17), self._v(3), self._v(3))
        self._text(p, 84, 11, 33, 17, "60", "#8FDBFF", 12)
        self._pen(p, C_MUTED, 2)                               # duran karakter
        p.setBrush(QColor(C_MUTED))
        p.drawEllipse(self._v(40), self._v(30), self._v(10), self._v(10))
        p.drawLine(self._v(45), self._v(40), self._v(45), self._v(56))
        p.drawLine(self._v(36), self._v(47), self._v(54), self._v(47))

    def _draw_tikla(self, p) -> None:
        self._monitor(p)
        self._pen(p, C_WARN, 2)                                # geri sayım
        p.setBrush(QColor("#3A3020"))
        p.drawEllipse(self._v(24), self._v(18), self._v(36), self._v(36))
        self._text(p, 24, 18, 36, 36, "10", C_WARN, 16)
        self._pen(p, C_TEXT, 2)                                # fare imleci (oyunun içine tıklanır)
        x, y = 82, 30
        for ax, ay, bx, by in ((0, 0, 0, 20), (0, 20, 5, 15), (5, 15, 10, 25), (10, 25, 13, 23), (13, 23, 8, 14),
                               (8, 14, 15, 14), (15, 14, 0, 0)):
            p.drawLine(self._v(x + ax), self._v(y + ay), self._v(x + bx), self._v(y + by))

    def _draw_bekle(self, p) -> None:
        self._pen(p, C_ACCENT, 2)                              # saat
        p.setBrush(QColor(C_LIST))
        p.drawEllipse(self._v(14), self._v(12), self._v(52), self._v(52))
        p.drawLine(self._v(40), self._v(38), self._v(40), self._v(20))
        p.drawLine(self._v(40), self._v(38), self._v(52), self._v(44))
        self._text(p, 8, 64, 64, 18, "1,5 dk", "#8FDBFF", 12)
        self._pen(p, C_MUTED, 2)                               # fare: dokunmayın
        p.setBrush(QColor(C_LIST))
        p.drawRoundedRect(self._v(88), self._v(18), self._v(26), self._v(40), self._v(12), self._v(12))
        p.drawLine(self._v(101), self._v(18), self._v(101), self._v(32))
        self._pen(p, C_WARN, 3)
        p.drawLine(self._v(80), self._v(62), self._v(122), self._v(14))

    def _draw_paket(self, p) -> None:
        self._pen(p, C_MUTED, 2)                               # zip dosyası
        p.setBrush(QColor(C_LIST))
        p.drawRoundedRect(self._v(18), self._v(12), self._v(46), self._v(60), self._v(4), self._v(4))
        for i in range(6):                                     # fermuar
            p.drawLine(self._v(38), self._v(18 + i * 8), self._v(44), self._v(18 + i * 8))
        self._text(p, 18, 56, 46, 14, "zip", C_MUTED, 11)
        self._pen(p, C_ACCENT, 3)                              # gönder
        p.drawLine(self._v(74), self._v(42), self._v(112), self._v(42))
        p.drawLine(self._v(112), self._v(42), self._v(100), self._v(32))
        p.drawLine(self._v(112), self._v(42), self._v(100), self._v(52))


class GuideWindow(ScaledWindow):
    """Ayarlar > Bilgisayar > "Nasıl yapılır?" (FPS deneyi düğmesinin yanında)."""

    start_clicked = Signal()            # "Başlat": deney başlasın (pencere kapanır)
    MIN_WIDTH = 460

    def __init__(self):
        super().__init__(None)
        self.setWindowTitle(f"{edition.NAME} — FPS deneyi nasıl yapılır?")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 12, 16, 12)
        outer.setSpacing(10)
        # Adımlar kaydırılan bir alanda: pencere daraltılınca (ya da dar bir ekrana sığdırılınca) satırlar katlanır,
        # yazılar üst üste binmez; sığmayan bölüm kaydırılır.
        page = QWidget()
        root = QVBoxLayout(page)
        root.setContentsMargins(0, 0, 6, 0)
        root.setSpacing(10)
        self.area = QScrollArea()
        self.area.setWidgetResizable(True)
        self.area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.area.setWidget(page)
        outer.addWidget(self.area, 1)
        root.addWidget(hint("FPS deneyi, canlı çevirinin oyunu yavaşlatıp yavaşlatmadığını ölçer. Yalnızca oyun "
                            "kasıyorsa ya da FPS belirgin düşüyorsa gerekir. Yaklaşık bir buçuk dakika sürer."))
        self.pictures: list[StepPicture] = []
        self.titles: list[QLabel] = []
        for number, (kind, title, text) in enumerate(STEPS, 1):
            row = QHBoxLayout()
            row.setSpacing(12)
            picture = StepPicture(kind)
            self.pictures.append(picture)
            row.addWidget(picture, 0, Qt.AlignmentFlag.AlignTop)
            column = QVBoxLayout()
            column.setSpacing(2)
            head = QLabel(f"{number}. {title}")
            head.setObjectName("adim")
            head.setWordWrap(True)
            self.titles.append(head)
            column.addWidget(head)
            body = hint(text)
            column.addWidget(body)
            column.addStretch(1)
            row.addLayout(column, 1)
            root.addLayout(row)
        root.addStretch(1)
        foot = QHBoxLayout()
        self.btn_close = QPushButton("Kapat")
        self.btn_close.clicked.connect(lambda: self.hide())
        self.btn_start = QPushButton("Başlat")
        self.btn_start.setObjectName("kip")                     # (mavi vurgulu düğme biçimi; bkz. gorunum.build_style)
        self.btn_start.setProperty("ad", "false")
        self.btn_start.setToolTip("Deneyi başlatır: 10 saniye içinde oyuna dönüp oyunun içine tıklayın.")
        self.btn_start.clicked.connect(lambda: self._start())
        foot.addWidget(self.btn_close)
        foot.addStretch(1)
        foot.addWidget(self.btn_start)
        outer.addLayout(foot)
        self.resize(560, 500)

    def _start(self) -> None:
        self.hide()
        self.start_clicked.emit()

    def set_running(self, running: bool) -> None:
        """Deney sürerken "Başlat" kapalıdır (ikinci kez başlatılmasın)."""
        self.btn_start.setEnabled(not running)
        self.btn_start.setText("Deney sürüyor…" if running else "Başlat")

    def scale_changed(self, scale: float) -> None:
        self.setMinimumWidth(int(self.MIN_WIDTH * scale))
        for picture in self.pictures:
            picture.set_scale(scale)
            picture.update()
