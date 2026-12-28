"""Yan ekrandaki küçük pencere: durum, canlı çeviri düğmesi, ayarlar düğmesi, son çeviriler (3 satır) ve pencerenin bir
kenarına sabitlenmiş kısayol şeridi.

Pencere dar olabilir (ör. dikey duran yan ekran): durum satırı alt satıra kayar, düğmeler sığmazsa durumun altına
iner, kısayol şeridi öğelerin arasından alt satıra geçer. Böylece pencere ~300 piksele kadar daraltılabilir.

Düzen: üstte iki satırlık durum (ne yapıyor; çeviri nereden geliyor) ve
"Canlı çeviri: Açık/Kapalı" düğmesi."""
from __future__ import annotations

import html

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont, QFontMetrics, QTextCursor
from PySide6.QtWidgets import QBoxLayout, QLabel, QPushButton, QTextBrowser, QVBoxLayout, QWidget

from . import edition
from .gorunum import ScaledWindow, repolish
from .hotkeys import ACTIONS, SHORT_TITLES, normalize, parse_hotkey, pretty_hotkey

LEVEL_COLOR = {"ok": "#81c784", "info": "#b0bec5", "warn": "#ffb74d", "error": "#e57373", "off": "#9e9e9e"}
KIND_COLOR = {"screen": "#4fc3f7", "info": "#b0bec5", "warn": "#ffb74d", "error": "#ef5350"}
HOTKEY_COLOR = "#8FDBFF"                 # şeritteki tuşlar (ürettikleri satırların mavisinin açığı)
# Kısayol şeridinin durabileceği yerler (ayarlarda görünen adlarıyla)
STRIP_EDGES = {"bottom": "Alt kenar", "top": "Üst kenar", "left": "Sol kenar", "right": "Sağ kenar",
               "off": "Gösterme"}
_STRIP_BORDER = {"bottom": "border-top", "top": "border-bottom", "left": "border-right", "right": "border-left"}
STRIP_LINK = "kisayollar"


def to_html(text: str) -> str:
    return html.escape(text or "").replace("\n", "<br>")


def _nbsp(text: str) -> str:
    """HTML'e çevirir ve boşlukları bölünmez yapar: bir kısayol satır sonunda ikiye bölünmesin."""
    return html.escape(text).replace(" ", "&nbsp;")


def hotkey_strip_html(hotkeys: dict | None, vertical: bool = False) -> str:
    """Atanmış kısayolları (ayarlardaki sırayla) şerit için HTML'e çevirir; sonuna 'değiştir' bağlantısı ekler."""
    items = []
    for action in ACTIONS:
        spec = normalize((hotkeys or {}).get(action))
        if not spec or parse_hotkey(spec) is None:
            continue
        key = (f'<span style="background-color:#1B3A4B; color:{HOTKEY_COLOR}; font-weight:bold;">'
               f'&nbsp;{_nbsp(pretty_hotkey(spec))}&nbsp;</span>')
        desc = f'<span style="color:#cfd8dc;">{_nbsp(SHORT_TITLES[action])}</span>'
        items.append((key, desc))
    link = f'<a href="{STRIP_LINK}" style="color:#8FDBFF;">değiştir</a>'
    if not items:
        return f'<span style="color:#9e9e9e;">Kısayol atanmadı</span>&nbsp;&nbsp; {link}'
    if vertical:
        blocks = "".join(f'<p style="margin-top:0px; margin-bottom:7px;">{key}<br>{desc}</p>' for key, desc in items)
        return f'{blocks}<p style="margin-top:0px; margin-bottom:0px;">{link}</p>'
    # Öğeler arasında normal boşluk var: pencere darsa şerit yalnızca öğelerin arasından alt satıra geçer.
    return "&nbsp;&nbsp;&nbsp; ".join(f"{key}&nbsp;{desc}" for key, desc in items) + f"&nbsp;&nbsp;&nbsp; {link}"


class MiniWindow(ScaledWindow):
    open_settings = Signal()
    open_hotkeys = Signal()
    copy_requested = Signal(str)
    closing = Signal()
    geometry_changed = Signal()      # pencere taşındı ya da boyutu değişti (yeri ve boyutu hatırlansın)
    live_clicked = Signal()          # "Canlı çeviri: Açık/Kapalı" düğmesine basıldı

    LIVE_ON, LIVE_OFF = "Canlı çeviri: Açık", "Canlı çeviri: Kapalı"

    def __init__(self, cfg):
        super().__init__(None)
        self.cfg = cfg
        self.setWindowTitle(edition.NAME)
        self._entries: dict[int, str] = {}
        self._next_id = 1
        self._hotkeys: dict = {}
        self._edge = "bottom"
        self._strip_pt = 10

        # Dış düzen: gövde + kısayol şeridi. Düzenin yönü, şeridin hangi kenara yapışacağını belirler.
        self._outer = QBoxLayout(QBoxLayout.Direction.TopToBottom, self)
        self._outer.setContentsMargins(0, 0, 0, 0)
        self._outer.setSpacing(0)
        body = QWidget(self)
        root = QVBoxLayout(body)
        # Üst kısım: solda durum (iki satır), sağda düğmeler. Durum yazısı pencerenin en küçük genişliğini zorlamaz,
        # alt satıra kayar; pencere HEAD_WIDE'dan darsa düğmeler durumun altına iner (bkz. resizeEvent).
        root.setContentsMargins(14, 10, 14, 10)
        root.setSpacing(8)
        self._head = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self._head.setSpacing(8)
        status_col = QVBoxLayout()
        status_col.setSpacing(2)
        self.status_label = QLabel()
        self.status_label.setObjectName("durum")
        self.status_label.setTextFormat(Qt.TextFormat.RichText)
        self.status_label.setWordWrap(True)
        status_col.addWidget(self.status_label)
        self.sub_label = QLabel()
        self.sub_label.setObjectName("altdurum")
        self.sub_label.setTextFormat(Qt.TextFormat.RichText)
        self.sub_label.setWordWrap(True)
        self.sub_label.setVisible(False)
        status_col.addWidget(self.sub_label)
        self._head.addLayout(status_col, 1)
        self.btn_live = QPushButton(self.LIVE_OFF)
        self.btn_live.setObjectName("canli")
        self.btn_live.setToolTip("Canlı çeviriyi açar ya da kapatır (kısayoluyla aynı): ekran sürekli izlenir, her "
                                 "yazının üstüne çevirisi konur.")
        self.btn_live.clicked.connect(lambda: self.live_clicked.emit())
        self._head.addWidget(self.btn_live, 0, Qt.AlignmentFlag.AlignTop)
        self.btn_settings = QPushButton("⚙ Ayarlar")
        self.btn_settings.setToolTip("Ayarlar ve tüm çeviriler")
        self.btn_settings.clicked.connect(lambda: self.open_settings.emit())
        self._head.addWidget(self.btn_settings, 0, Qt.AlignmentFlag.AlignTop)
        root.addLayout(self._head)

        self.view = QTextBrowser()
        self.view.setOpenLinks(False)
        self.view.setOpenExternalLinks(False)
        self.view.anchorClicked.connect(self._on_anchor)
        self.view.document().setMaximumBlockCount(300)
        root.addWidget(self.view, 1)
        self._outer.addWidget(body, 1)

        self.strip = QLabel()
        self.strip.setObjectName("kisayolSeridi")
        self.strip.setTextFormat(Qt.TextFormat.RichText)
        self.strip.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self.strip.setOpenExternalLinks(False)
        self.strip.setToolTip("Bu kısayollar oyun içindeyken de çalışır. Değiştirmek için 'değiştir'e tıklayın.")
        self.strip.linkActivated.connect(lambda _link: self.open_hotkeys.emit())
        self._outer.addWidget(self.strip, 0)

        self.set_font_size(int(cfg.get("ui.mini_font_pt", 15) or 15))
        self.set_live(False)
        self.set_hotkeys(cfg.get("hotkeys") or {})
        self.set_strip_edge(cfg.get("ui.hotkey_strip") or "bottom")
        self.set_on_top(bool(cfg.get("ui.mini_on_top", False)))
        self.set_status("Başlatılıyor…", "info")

    # --- ayarlar ---------------------------------------------------------------------
    def set_font_size(self, pt: int) -> None:
        pt = max(9, min(36, int(pt)))
        font = QFont("Segoe UI")
        font.setPointSize(pt)
        self.view.setFont(font)
        self._small_pt = max(8, int(pt * 0.65))
        self._strip_pt = max(9, round(pt * 0.7))
        # 3 satır görünecek kadar yükseklik
        self.view.setMinimumHeight(QFontMetrics(font).lineSpacing() * 3 + 16)
        self._style_strip()

    def set_on_top(self, on: bool) -> None:
        visible = self.isVisible()
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, bool(on))
        if visible:
            self.show()

    def set_status(self, text: str, level: str = "info") -> None:
        color = LEVEL_COLOR.get(level, LEVEL_COLOR["info"])
        text = (text or "").lstrip("● ")              # (nokta burada, durumun rengiyle konur: iki nokta olmasın)
        self.status_label.setText(f'<span style="color:{color};">●</span> '
                                  f'<span style="color:#E8EAED;">{html.escape(text)}</span>')

    def set_sub_status(self, text: str, level: str = "info") -> None:
        """Durumun altındaki ikinci satır: çeviri nereden geliyor (çevrim içi/dışı, hangi hizmet)."""
        color = LEVEL_COLOR.get(level, "") if level in ("warn", "error") else ""
        style = f' style="color:{color};"' if color else ""
        self.sub_label.setText(f"<span{style}>{html.escape(text or '')}</span>")
        self.sub_label.setVisible(bool(text))

    def set_live(self, on: bool) -> None:
        """Canlı çeviri düğmesinin yazısı ve rengi (açıkken yeşil)."""
        self.btn_live.setText(self.LIVE_ON if on else self.LIVE_OFF)
        self.btn_live.setProperty("acik", "true" if on else "false")
        repolish(self.btn_live)

    def _text_w(self, text: str) -> int:
        return QFontMetrics(self.font()).horizontalAdvance(text)

    HEAD_WIDE = 560         # pencere bundan (ekranın ölçeğiyle çarpılır) darsa düğmeler durumun altına iner

    def _fit_head(self) -> None:
        wide = self.width() >= self.HEAD_WIDE * max(1.0, self._ui_scale)
        self._head.setDirection(QBoxLayout.Direction.LeftToRight if wide else QBoxLayout.Direction.TopToBottom)

    def scale_changed(self, scale: float) -> None:
        self._fit_head()

    def resizeEvent(self, event) -> None:  # noqa: N802
        try:
            super().resizeEvent(event)
        except Exception:
            pass
        self._fit_head()
        self.geometry_changed.emit()

    def moveEvent(self, event) -> None:  # noqa: N802
        super().moveEvent(event)
        self.geometry_changed.emit()

    # --- kısayol şeridi -------------------------------------------------------------------
    def set_hotkeys(self, hotkeys: dict | None) -> None:
        """Şeritteki kısayolları yeniler (ayarlardan bir kısayol değişince çağrılır)."""
        self._hotkeys = dict(hotkeys or {})
        self._render_strip()

    def set_strip_edge(self, edge: str) -> None:
        """Kısayol şeridini pencerenin bir kenarına yapıştırır: bottom | top | left | right; "off" gizler."""
        edge = edge if edge in STRIP_EDGES else "bottom"
        self._edge = edge
        if edge == "off":
            self.strip.setVisible(False)
            return
        direction = {"bottom": QBoxLayout.Direction.TopToBottom, "top": QBoxLayout.Direction.BottomToTop,
                     "right": QBoxLayout.Direction.LeftToRight, "left": QBoxLayout.Direction.RightToLeft}[edge]
        self._outer.setDirection(direction)
        vertical = self._vertical()
        self.strip.setWordWrap(not vertical)
        self.strip.setAlignment(Qt.AlignmentFlag.AlignLeft
                                | (Qt.AlignmentFlag.AlignTop if vertical else Qt.AlignmentFlag.AlignVCenter))
        self._style_strip()
        self._render_strip()
        self.strip.setVisible(True)

    def strip_edge(self) -> str:
        return self._edge

    def strip_visible(self) -> bool:
        return self._edge != "off"

    def _vertical(self) -> bool:
        return self._edge in ("left", "right")

    def _style_strip(self) -> None:
        border = _STRIP_BORDER.get(self._edge, "border-top")
        padding = "10px 14px" if self._vertical() else "8px 14px"
        self.strip.setStyleSheet(
            f"QLabel#kisayolSeridi {{ background-color: #18191c; color: #C9D1D9; {border}: 1px solid #3c4043; "
            f"padding: {padding}; font-size: {self._strip_pt}pt; }}")

    def _render_strip(self) -> None:
        self.strip.setText(hotkey_strip_html(self._hotkeys, vertical=self._vertical()))

    # --- satırlar -----------------------------------------------------------------------
    def add_line(self, kind: str, label: str, original: str, translation: str) -> None:
        text = translation or original
        if not text:
            return
        eid = self._next_id
        self._next_id += 1
        self._entries[eid] = text
        if len(self._entries) > 400:
            for old in sorted(self._entries)[:100]:
                self._entries.pop(old, None)
        color = KIND_COLOR.get(kind, "#b0bec5")
        small = self._small_pt
        parts = [f'<span style="color:{color}; font-weight:bold; font-size:{small}pt;">{html.escape(label)}</span> ',
                 f'<a href="copy:{eid}" style="color:#ffffff; text-decoration:none;">{to_html(text)}</a>']
        if original and translation and original != translation:
            parts.append(f' <span style="color:#8d8d8d; font-size:{small}pt;">({to_html(original)})</span>')
        self.view.append("".join(parts))
        self.view.moveCursor(QTextCursor.MoveOperation.End)
        bar = self.view.verticalScrollBar()
        # Kısa satırda en alta inilir; 3 satıra sığmayan uzun bir çevirinin (ör. tüm ekran) ise başı gösterilir.
        try:
            doc = self.view.document()
            top = int(doc.documentLayout().blockBoundingRect(doc.lastBlock()).top())
            bar.setValue(min(top, bar.maximum()))
        except Exception:
            bar.setValue(bar.maximum())

    def _on_anchor(self, url) -> None:
        value = url.toString()
        if value.startswith("copy:"):
            try:
                text = self._entries.get(int(value.split(":", 1)[1]))
            except ValueError:
                text = None
            if text:
                self.copy_requested.emit(text)

    def closeEvent(self, event) -> None:  # noqa: N802
        self.closing.emit()
        event.accept()
