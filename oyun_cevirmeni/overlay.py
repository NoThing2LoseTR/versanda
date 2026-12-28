"""Oyunun üstünde duran şeffaf, tıklama geçirgen katman ve ekran alanı seçici."""
from __future__ import annotations

import difflib
import logging
import time

from PySide6.QtCore import QRect, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QWidget

from . import edition, winutil

log = logging.getLogger(__name__)


def _fv(flag) -> int:
    try:
        return int(flag)
    except TypeError:
        return int(flag.value)


WRAP_CENTER = _fv(Qt.AlignmentFlag.AlignHCenter) | _fv(Qt.AlignmentFlag.AlignTop) | _fv(Qt.TextFlag.TextWordWrap)
WRAP_LEFT = _fv(Qt.AlignmentFlag.AlignLeft) | _fv(Qt.AlignmentFlag.AlignTop) | _fv(Qt.TextFlag.TextWordWrap)


def screen_dpr(screen) -> float:
    try:
        return float(screen.devicePixelRatio()) or 1.0
    except Exception:
        return 1.0


def screen_physical_rect(screen) -> tuple[int, int, int, int]:
    """Ekranın fiziksel piksel cinsinden alanı (ekran görüntüsü için)."""
    g = screen.geometry()
    d = screen_dpr(screen)
    return g.x(), g.y(), round(g.width() * d), round(g.height() * d)


def make_font(px: float, bold: bool = False) -> QFont:
    font = QFont("Segoe UI")
    font.setPixelSize(max(9, int(px)))
    font.setBold(bold)
    return font


class Line:
    __slots__ = ("text", "font", "color", "flags")

    def __init__(self, text: str, font: QFont, color: QColor, flags: int = WRAP_CENTER):
        self.text = text
        self.font = font
        self.color = color
        self.flags = flags


def measure(lines: list[Line], max_text_w: int) -> tuple[list[int], int]:
    heights = []
    widest = 0
    for ln in lines:
        rect = QFontMetrics(ln.font).boundingRect(QRect(0, 0, max_text_w, 100000), ln.flags, ln.text)
        heights.append(rect.height())
        widest = max(widest, rect.width())
    return heights, min(widest + 4, max_text_w)  # +4: yuvarlama yüzünden fazladan satır kaymasın


def block_height(heights: list[int], pad: int, gap: int) -> int:
    return sum(heights) + gap * max(0, len(heights) - 1) + 2 * pad


def draw_block(p: QPainter, x: int, y: int, w: int, lines: list[Line], heights: list[int],
               pad: int, gap: int, bg: QColor, border: QColor | None = None, radius: int = 12,
               min_h: int = 0) -> int:
    """Yazıyı arka planıyla çizer. min_h: arka plan en az bu boyda (yazı dikeyde ortalanır): şerit İngilizce
    yazının tamamını örtsün. Önceden arka plan çevirinin boyunda çiziliyordu; Türkçesi daha az satır tutunca
    İngilizcenin son satırı ("Mist. Lasts 15s.", "over 10s.") şeridin altında açıkta kalıyordu."""
    text_h = block_height(heights, pad, gap)
    total = max(text_h, int(min_h))
    if border is not None:
        p.setPen(QPen(QBrush(border), 2))
    else:
        p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QBrush(bg))
    p.drawRoundedRect(QRect(x, y, w, total), radius, radius)
    cy = y + pad + (total - text_h) // 2
    for ln, h in zip(lines, heights):
        p.setFont(ln.font)
        p.setPen(ln.color)
        p.drawText(QRect(x + pad, cy, w - 2 * pad, h), ln.flags, ln.text)
        cy += h + gap
    return total


def place_strips(boxes, sizes, width: int, height: int, margin: int = 3) -> list[tuple[int, int, int, int]]:
    """Her yazının çeviri şeridinin yeri. Sırayla denenir: yazının hemen üstü, sağı, solu, altı; bunlar başka bir
    yazıyı ya da şeridi kapatıyorsa en son yazının kendi üstüne (İngilizcesini örterek) konur. Şerit yazının
    genişliğini pek aşmaz (uzun çeviri alt satırlara iner), böylece ekranın öbür ucuna uzanmaz.
    boxes: yazıların (x, y, w, h) alanları, sizes: şeritlerin (w, h) boyutları; hepsi pencere koordinatında."""
    def hit(a, b) -> bool:
        return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]

    texts = [(x - 2, y - 2, w + 4, h + 4) for x, y, w, h in boxes]
    placed: list[tuple[int, int, int, int]] = []
    for i, ((bx, by, bw, bh), (sw, sh)) in enumerate(zip(boxes, sizes)):
        sw, sh = int(min(sw, width)), int(min(sh, height))
        others = [t for j, t in enumerate(texts) if j != i]

        def fit(ox, oy):
            return (max(0, min(int(ox), width - sw)), max(0, min(int(oy), height - sh)), sw, sh)
        options = [
            (fit(bx, by - sh - margin), texts),                 # üstü
            (fit(bx + bw + 3 * margin, by), texts),             # sağı
            (fit(bx - sw - 3 * margin, by), texts),             # solu
            (fit(bx, by + bh + margin), texts),                 # altı
            (fit(bx, by), others),                              # kendi üstü (İngilizcesini örter)
        ]
        chosen = None
        for rect, avoid in options:
            if any(hit(rect, t) for t in avoid) or any(hit(rect, q) for q in placed):
                continue
            chosen = rect
            break
        if chosen is None:   # hiçbir yerde boşluk yok: yazının kendi üstüne
            chosen = options[-1][0]
        placed.append(chosen)
    return placed


def _norm_text(text) -> str:
    return " ".join(str(text or "").split()).lower()


def is_new_line(old: str, new: str) -> bool:
    """Aynı yerdeki yazı yeni bir diyalog satırı mı (yoksa aynı satırın yeniden/uzayarak okunması mı)?"""
    a, b = _norm_text(old), _norm_text(new)
    if not a or not b or a == b or a in b or b in a:
        return False
    if _part_of(a, b) or _part_of(b, a):
        return False
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() < 0.6


def _part_of(part: str, whole: str) -> bool:
    """`part`, `whole`un bir parçasının (bir-iki harfi başka okunmuş) hâli mi?

    Örnek: iki satırlı altyazının ikinci satırı önce tek başına ve bozuk okundu ("alls you, he
    says."), sonra iki satır birlikte ("…"A fix to what ails you," he says."). Parça bütünün içinde harfi harfine
    geçmediği ("alls" / "ails") ve bütüne oranla kısa olduğu için "yeni diyalog satırı geldi" sayıldı; parçanın
    yanlış çevirisi ("hepiniz hoş geldiniz, diyor.") "önceki satır" diye doğru şeridin üstünde saniyelerce soluk
    kaldı. Parçanın en uzun ortak yeri bütünle hizalanır; o hizadaki pencere parçaya %80 benziyorsa parçadır."""
    if len(part) < 8 or len(part) > len(whole):
        return False
    matcher = difflib.SequenceMatcher(None, part, whole, autojunk=False)
    best = matcher.find_longest_match(0, len(part), 0, len(whole))
    if best.size < 4:
        return False
    start = max(0, best.b - best.a)
    window = whole[start:start + len(part)]
    return difflib.SequenceMatcher(None, part, window, autojunk=False).ratio() >= 0.8


def _stacked(blocks: list) -> bool:
    """Yazılardan ikisi alt alta, aynı sütunda mı (seçenek listesi gibi)?"""
    for i, a in enumerate(blocks):
        ax, ay, aw, ah = a["rect"]
        for b in blocks[i + 1:]:
            bx, by, bw, bh = b["rect"]
            if ax < bx + bw and bx < ax + aw and abs((ay + ah / 2) - (by + bh / 2)) > max(ah, bh) * 0.6:
                return True
    return False


def same_spot(a, b) -> bool:
    """İki yazı (x, y, w, h) ekranda aynı yerde mi (altyazı satırı: yan yana biner, dikey ortaları yakın)?"""
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    if ax >= bx + bw or bx >= ax + aw:
        return False
    return abs((ay + ah / 2) - (by + bh / 2)) <= max(ah, bh, 1)


class OverlayWindow(QWidget):
    """Tüm oyun ekranını kaplayan, tıklamaları oyuna geçiren, ekran görüntüsüne çıkmayan katman."""

    def __init__(self, cfg):
        flags = (Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
                 | Qt.WindowType.Tool | Qt.WindowType.WindowTransparentForInput
                 | Qt.WindowType.WindowDoesNotAcceptFocus | Qt.WindowType.NoDropShadowWindowHint)
        super().__init__(None, flags)
        self.cfg = cfg
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setWindowTitle(f"{edition.NAME} katmanı")
        self.enabled = True
        self.region_flash: dict | None = None
        self.toast: dict | None = None
        self.strips: list[dict] = []      # yerinde çeviri şeritleri (yazıların hemen üstünde)
        self.strips_live = False
        self._strips_t = 0.0
        self.live = False                 # canlı çeviri açıkken pencere hep açık kalır (sık aç-kapa oyunu takıltır)
        self._native_hwnd = None          # pencere ayarlarının yapıldığı pencere (bir kez yapılır)
        self.capture_excluded = None      # şeritler ekran görüntüsünden gizli mi (False: kendi şeridimizi okuruz)
        self.probe: dict | None = None    # FPS deneyi sürerken: {"visible": bool, "label": str} (bkz. set_probe)
        self._probe_excluded = None       # deney gizlemeyi değiştirdiyse, önceki durum (geri konur)
        # Son set_probe'un sonucu: (pencere açık mı, ekran görüntüsünden gizli mi). Deney iş parçacığı günlüğe yazmak
        # için okur (yalnızca okuma; arayüz iş parçacığında tek atamayla yazılır).
        self.probe_state: tuple = (False, None)
        self._repaints = 0                # tanı: 30 sn'de kaç kez çizildi
        self._stats_t = time.monotonic()
        self._last_fg = None              # en son üste alındığında öndeki pencere
        self._strip_blocks: list = []     # şeritlerin kaynağı (ayar değişince yeniden yerleştirmek için)
        self.prev_line: dict | None = None   # yeni diyalog satırının üstünde soluk duran önceki satırın çevirisi
        self._gone: list[dict] = []       # az önce kalkan şeritler (yerine yeni satır gelirse önceki satır olur)
        self._geo = QRect()
        self._dpr = 1.0
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(300)
        self._top_timer = QTimer(self)
        self._top_timer.timeout.connect(self._keep_on_top)
        self._top_timer.start(2000)

    # --- konum / görünürlük -------------------------------------------------------
    def set_screen(self, screen) -> None:
        self._geo = QRect(screen.geometry())
        self._dpr = screen_dpr(screen)
        self.setGeometry(self._geo)
        self.update()

    def set_enabled(self, on: bool) -> None:
        self.enabled = bool(on)
        self._refresh()

    def _has_content(self) -> bool:
        return bool(self.region_flash or self.toast or self.strips or self.prev_line)

    def _want_visible(self) -> bool:
        """Canlı çeviri açıkken pencere hep açık kalır: şerit gelip gittikçe pencereyi açıp kapamak oyunun görüntü
        yolunu her seferinde değiştirip ağır takılmaya yol açıyordu ."""
        if self.probe is not None:        # FPS deneyi: pencereyi deney açıp kapatır (ayarlara bakmadan)
            return bool(self.probe["visible"])
        return self.enabled and (self.live or self._has_content())

    def set_probe(self, visible, label: str = "", excluded=None) -> None:
        """FPS deneyi (deney.py) için pencereyi zorla gösterir ya da gizler.

        visible None: deney bitti, olağan davranışa dönülür (gizleme de eski hâline gelir). True: pencere açık;
        label boşsa tamamen saydam, doluysa sağ kenarda küçük bir etiket çizilir. excluded: ekran görüntüsünden
        gizleme açık (True) / kapalı (False) / dokunma (None)."""
        if visible is None:
            self.probe = None
            if self._probe_excluded is not None and self._native_hwnd:
                self.capture_excluded = winutil.set_capture_exclusion(self._native_hwnd, True)
            self._probe_excluded = None
            self._refresh()
            self.probe_state = (bool(self.isVisible()), self.capture_excluded)
            return
        self.probe = {"visible": bool(visible), "label": str(label or "")}
        self.toast = None                  # (önceki bildirim deneyin ölçtüğü duruma karışmasın)
        self._refresh()
        if visible and excluded is not None and self._native_hwnd:
            if self._probe_excluded is None:
                self._probe_excluded = bool(self.capture_excluded)
            self.capture_excluded = winutil.set_capture_exclusion(self._native_hwnd, bool(excluded))
        self.probe_state = (bool(self.isVisible()), self.capture_excluded)

    def _refresh(self, repaint: bool = True) -> None:
        want = self._want_visible()
        if want and not self.isVisible():
            self.setGeometry(self._geo)
            self.show()
            self._apply_native()
        elif not want and self.isVisible():
            self.hide()
        if want and repaint:
            self._repaints += 1
            self.update()

    def _apply_native(self) -> None:
        """Tıklama geçirgenlik, ekran görüntüsünden gizlenme, en üstte durma: pencere başına bir kez."""
        hwnd = int(self.winId())
        if hwnd == self._native_hwnd:
            return
        self._native_hwnd = hwnd
        self._last_fg = None
        winutil.make_click_through(hwnd)
        self.capture_excluded = winutil.exclude_from_capture(hwnd)
        if self.capture_excluded is False:
            log.warning("Kaplama ekran görüntüsünden gizlenemedi: şeritler yazının üstüne değil yanına konacak")
        else:
            log.info("Kaplama ekran görüntüsünden gizli: %s", self.capture_excluded)
        winutil.set_topmost(hwnd)

    def _keep_on_top(self) -> None:
        """Öne başka bir pencere geldiyse yeniden en üste al; her seferinde değil (oyunu boşuna yormasın)."""
        if not self.isVisible():
            return
        fg = winutil.foreground_window()
        if fg == self._last_fg:
            return
        self._last_fg = fg
        winutil.set_topmost(int(self.winId()))

    def _local(self, rect) -> QRect:
        """Fiziksel ekran koordinatını bu pencerenin (mantıksal) koordinatına çevirir."""
        x, y, w, h = rect
        d = self._dpr or 1.0
        return QRect(round((x - self._geo.x()) / d), round((y - self._geo.y()) / d), round(w / d), round(h / d))

    # --- yerinde çeviri şeritleri ---------------------------------------------------------------
    def set_live(self, on: bool) -> None:
        self.live = bool(on)
        if not self.live:
            self.strips = []
            self._strip_blocks = []
            self.prev_line = None
            self._gone = []
        self._refresh()

    def show_strips(self, rect, blocks, live: bool) -> None:
        """Her İngilizce yazının hemen üstüne gri bir şerit çekip çevirisini yazar."""
        if live and not self.live:
            return   # canlı çeviri az önce kapatıldı: geç gelen okuma şeritleri geri getirmesin
        old = [s["rect"] for s in self.strips] + self._prev_rects()
        new_blocks = list(blocks or [])
        now = time.monotonic()
        if live:
            self._track_previous(self._strip_blocks, new_blocks, now)
        else:
            self.prev_line, self._gone = None, []
        self._strip_blocks = new_blocks
        self.strips = self._layout_strips(self._strip_blocks)
        self._layout_previous()
        self.strips_live = bool(live)
        self._strips_t = now
        self._repaint_strips(old)

    def relayout_strips(self) -> None:
        """Ayar (ör. şeridin yeri) değişince ekrandaki şeritleri yeniden yerleştirir."""
        old = [s["rect"] for s in self.strips] + self._prev_rects()
        self.strips = self._layout_strips(self._strip_blocks) if self.strips else []
        if not self.cfg.get("screen.previous_line", True):
            self.prev_line = None
        self._layout_previous()
        self._repaint_strips(old)

    # --- önceki diyalog satırı (yenisinin üstünde soluk) -----------------------------------------
    def _prev_seconds(self) -> float:
        ui = self.cfg.get("ui") or {}
        return float(ui.get("previous_line_seconds", 3.0) or 0.0)

    def _prev_rects(self) -> list:
        lay = (self.prev_line or {}).get("layout")
        return [lay["rect"]] if lay else []

    def _dialogue_zone(self, rect) -> bool:
        """Altyazı yeri: ekranın alt kısmı ve ekranın ortasına ortalı (altyazı ortalanır; ortadan sapması ekran
        eninin ~%1'i). Eşya kutusunun açıklaması, menü, seçenek listesi değil: satıcı ekranında
        bir eşyanın açıklamasının çevirisi sonraki eşyanın kutusunun üstünde 3 sn kaldı ("Pipe Bomb"un açıklaması
        "Ammo Box"unkinin, "Cephane Kutusu" "Dull Steel Ring"inkinin üstünde: kutular ortadan %17-%20 sapıktı)."""
        r = self._local(rect)
        W, H = max(1, self._geo.width()), max(1, self._geo.height())
        cx, cy = r.x() + r.width() / 2, r.y() + r.height() / 2
        return cy >= 0.6 * H and abs(cx - W / 2) <= 0.05 * W

    def _track_previous(self, old_blocks: list, new_blocks: list, now: float) -> None:
        """Diyalog ilerleyince (aynı yere yeni satır gelince) önceki satırın çevirisi yenisinin üstünde birkaç saniye
        soluk kalır: okumayı bitiremeden geçen satır başka yere bakmadan tamamlanabilsin. Satır kendiliğinden
        kalkınca (diyalog bitti, kutu kapandı) bir şey kalmaz."""
        if not self.cfg.get("screen.previous_line", True) or self._prev_seconds() <= 0:
            self.prev_line, self._gone = None, []
            return
        new_norms = {_norm_text(b.get("text")) for b in new_blocks}
        old_norms = {_norm_text(b.get("text")) for b in old_blocks}
        for b in old_blocks:   # yalnızca altyazı: eşya kutusunun açıklaması "önceki satır" olmaz
            if _norm_text(b.get("text")) not in new_norms and b.get("translation") and b.get("rect") \
                    and self._dialogue_zone(b["rect"]):
                self._gone.append({"block": b, "t": now})
        self._gone = [g for g in self._gone if now - g["t"] <= 1.5][-6:]
        if self.prev_line is not None:   # altındaki satır hâlâ ekranda mı?
            anchor = self.prev_line["anchor"]
            if not any(same_spot(anchor["rect"], b["rect"]) and not is_new_line(anchor.get("text"), b.get("text"))
                       for b in new_blocks if b.get("rect")):
                self.prev_line = None
            elif self.prev_line.get("text") and any(
                    same_spot(anchor["rect"], b["rect"]) and not is_new_line(self.prev_line["text"], b.get("text"))
                    for b in new_blocks if b.get("rect")):
                # "Önceki satır" aslında şimdiki satırın yarım okunuşu olabilir. Örnek:
                # altyazının ilk okunuşu "…with that old Wludt" çevrilip şerit oldu, hemen ardından
                # ikinci satırın parçası onun yerine geçti, o parçanın yanlış çevirisi de doğru şeridin üstünde
                # "önceki satır" diye 3 sn durdu. Önceki satır, yerine gelen yazının bir parçasıysa gösterilmez.
                self.prev_line = None
        fresh = [b for b in new_blocks if b.get("rect") and _norm_text(b.get("text")) not in old_norms
                 and self._dialogue_zone(b["rect"])]
        if _stacked(fresh):
            return   # aynı anda alt alta birkaç yeni yazı: diyalog seçenekleri (menü), altyazı değil
        for b in fresh:
            for g in reversed(self._gone):
                ob = g["block"]
                lh_old = float(ob.get("line_h") or ob["rect"][3] or 1)
                lh_new = float(b.get("line_h") or b["rect"][3] or 1)
                if (same_spot(ob["rect"], b["rect"]) and is_new_line(ob.get("text"), b.get("text"))
                        and max(lh_old, lh_new) / max(1.0, min(lh_old, lh_new)) <= 1.4):
                    self.prev_line = {"translation": ob["translation"], "text": ob.get("text"),
                                      "until": now + self._prev_seconds(),
                                      "anchor": {"text": b.get("text"), "rect": tuple(b["rect"])}, "layout": None}
                    self._gone.remove(g)
                    break

    def _layout_previous(self) -> None:
        """Önceki satırı yeni satırın şeridinin hemen üstüne (yer yoksa altına) yerleştirir."""
        if not self.prev_line:
            return
        self.prev_line["layout"] = None
        anchor = self.prev_line["anchor"]
        idx = next((i for i, b in enumerate(self._strip_blocks)
                    if b.get("rect") and same_spot(anchor["rect"], b["rect"])
                    and not is_new_line(anchor.get("text"), b.get("text"))), None)
        if idx is None or idx >= len(self.strips):
            return
        s = self.strips[idx]
        r = s["rect"]
        W, H = max(1, self._geo.width()), max(1, self._geo.height())
        px = max(13.0, float(s.get("px") or 16.0) * 0.9)
        pad = max(3, int(px * 0.2))
        max_w = int(min(W * 0.7, max(r.width(), W * 0.35)))
        lines = [Line(self.prev_line["translation"], make_font(px), QColor(200, 200, 200), WRAP_CENTER)]
        heights, text_w = measure(lines, max(40, max_w - 2 * pad))
        w = min(W, text_w + 2 * pad)
        h = block_height(heights, pad, 0)
        x = max(0, min(r.x() + (r.width() - w) // 2, W - w))
        y = r.y() - h - 4
        if y < 0:
            y = min(H - h, r.y() + r.height() + 4)
        self.prev_line["layout"] = {"rect": QRect(x, y, w, h), "lines": lines, "heights": heights, "pad": pad}

    def _repaint_strips(self, old_rects) -> None:
        """Yalnızca şeritlerin eski ve yeni yerini yeniden çizer (tüm ekranı değil: oyun takılmasın)."""
        was_visible = self.isVisible()
        self._refresh(repaint=False)
        if not self.isVisible():
            return
        rects = list(old_rects) + [s["rect"] for s in self.strips] + self._prev_rects()
        self._repaints += 1
        if not was_visible or not rects:
            self.update()
            return
        x0 = min(r.x() for r in rects) - 2
        y0 = min(r.y() for r in rects) - 2
        x1 = max(r.x() + r.width() for r in rects) + 2
        y1 = max(r.y() + r.height() for r in rects) + 2
        self.update(QRect(x0, y0, x1 - x0, y1 - y0))

    def clear_strips(self) -> None:
        old = [s["rect"] for s in self.strips] + self._prev_rects()
        self.strips = []
        self._strip_blocks = []
        self.prev_line, self._gone = None, []
        self._repaint_strips(old)

    def _layout_strips(self, blocks: list[dict]) -> list[dict]:
        if not blocks:
            return []
        W, H = max(1, self._geo.width()), max(1, self._geo.height())
        d = self._dpr or 1.0
        ui = self.cfg.get("ui") or {}
        scale = float(ui.get("font_scale", 1.0) or 1.0)
        # Yazının tam üstüne ancak şeritlerimiz ekran görüntüsünden gizliyse: yoksa kendi şeridimizi okuyup
        # İngilizcesini göremeyiz (şeritler gelip giderek döner, oyun yorulur)
        if self.cfg.get("screen.strip_over", True) and self.capture_excluded is not False:
            return self._layout_over(blocks, W, H, d, scale)
        boxes, sizes, contents = [], [], []
        for b in blocks:
            r = self._local(b["rect"])
            boxes.append((r.x(), r.y(), r.width(), r.height()))
            px = max(14.0, min(34.0, float(b.get("line_h") or r.height() * d) / d * 0.8 * scale + self._extra_px()))
            pad = max(4, int(px * 0.3))
            lines = [Line(b["translation"], make_font(px), QColor(255, 255, 255), WRAP_LEFT)]
            # Şerit, İngilizce yazının genişliğini pek aşmaz: uzun çeviri sağa uzamaz, alt satırlara iner.
            # Kısa yazıda (ör. "Barrier") çevirinin sığacağı kadar yer verilir.
            max_w = int(min(W * 0.6, max(r.width() * 1.15, min(px * 14, W * 0.3))))
            heights, text_w = measure(lines, max(40, max_w - 2 * pad))
            sizes.append((text_w + 2 * pad, block_height(heights, pad, 0)))
            contents.append((lines, heights, pad, px))
        out = []
        for (x, y, w, h), (lines, heights, pad, px), b in zip(place_strips(boxes, sizes, W, H), contents, blocks):
            out.append({"rect": QRect(x, y, w, h), "lines": lines, "heights": heights, "pad": pad,
                        "text": b["translation"], "px": px})
        return out

    def _extra_px(self) -> float:
        """Şerit yazısına eklenen büyüklük (ayar: punto; 1 punto ≈ 1,33 piksel)."""
        ui = self.cfg.get("ui") or {}
        return float(ui.get("strip_font_add_pt", 2) or 0) * 4.0 / 3.0

    def _layout_over(self, blocks: list[dict], W: int, H: int, d: float, scale: float) -> list[dict]:
        """Çeviri, İngilizce yazının tam üstüne yazılır (İngilizcesi örtülür). Yazı önce İngilizcenin alanına
        sığdırılır (gerekirse biraz küçülür); yine sığmazsa şerit aşağı doğru uzar."""
        out = []
        for b in blocks:
            r = self._local(b["rect"])
            base = max(14.0, min(34.0, float(b.get("line_h") or r.height() * d) / d * 0.85 * scale
                                 + self._extra_px()))
            one_line = r.height() < base * 1.9
            max_w = int(min(W, max(r.width() * (1.3 if one_line else 1.0), base * 6)))
            px, lines, heights, text_w, pad = base, None, None, 0, 0
            while True:
                pad = max(3, int(px * 0.2))
                lines = [Line(b["translation"], make_font(px), QColor(255, 255, 255), WRAP_LEFT)]
                heights, text_w = measure(lines, max(30, max_w - 2 * pad))
                if block_height(heights, pad, 0) <= r.height() + 4 or px <= max(13.0, base * 0.88):
                    break
                px = max(13.0, px * 0.94)         # İngilizcenin alanına sığsın diye azıcık küçült; olmazsa uzar
            # OCR'ın kutusu harflere sıkı oturuyor; harflerin kenarı ve gölgesi şeridin dışında kalmasın diye şerit
            # her yandan azıcık taşar
            m = max(2, round(float(b.get("line_h") or r.height() * d) / d * 0.08))
            w = min(W, max(r.width(), text_w + 2 * pad) + 2 * m)
            h = min(H, max(r.height(), block_height(heights, pad, 0)) + 2 * m)
            x = max(0, min(r.x() - m, W - w))
            y = max(0, min(r.y() - m, H - h))
            out.append({"rect": QRect(x, y, w, h), "lines": lines, "heights": heights, "pad": pad,
                        "text": b["translation"], "px": px})
        return out

    def flash_region(self, rect, seconds: float = 1.5) -> None:
        self.region_flash = {"rect": tuple(rect), "until": time.monotonic() + seconds}
        self._refresh()

    def show_toast(self, text: str, seconds: float = 2.5) -> None:
        self.toast = {"text": text, "until": time.monotonic() + seconds}
        self._refresh()

    def _tick(self) -> None:
        now = time.monotonic()
        ui = self.cfg.get("ui") or {}
        changed = False
        if self.region_flash and now > self.region_flash["until"]:
            self.region_flash = None
            changed = True
        if self.toast and now > self.toast["until"]:
            self.toast = None
            changed = True
        if self.strips and not self.strips_live:
            if now - self._strips_t > float(ui.get("screen_text_seconds", 20)):
                self.strips = []
                changed = True
        if self.prev_line and now > self.prev_line["until"]:
            old = self._prev_rects()
            self.prev_line = None
            self._repaint_strips(old)   # yalnızca onun yeri yeniden çizilir
        if changed:
            self._refresh()
        if now - self._stats_t >= 30.0:
            if self._repaints:
                log.info("Kaplama: son %d sn'de %d kez çizildi, %d şerit", int(now - self._stats_t), self._repaints,
                         len(self.strips))
            self._repaints, self._stats_t = 0, now

    # --- çizim ---------------------------------------------------------------------
    def paintEvent(self, event) -> None:  # noqa: N802 (Qt adı)
        p = QPainter(self)
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
            self._paint(p)
        finally:
            p.end()

    def _paint(self, p: QPainter) -> None:
        W, H = self.width(), self.height()
        ui = self.cfg.get("ui") or {}
        scale = float(ui.get("font_scale", 1.0) or 1.0)
        alpha = int(255 * max(0.25, min(1.0, float(ui.get("overlay_opacity", 0.75)))))
        base = max(15, int(H * 0.024 * scale))
        pad = max(8, base // 3)
        gap = max(3, base // 8)

        if self.probe is not None:
            # FPS deneyi: yalnızca (varsa) adım etiketi. Sağ üstteki FPS sayacını kapatmasın diye biraz aşağıda.
            if self.probe["visible"] and self.probe["label"]:
                lines = [Line(self.probe["label"], make_font(base * 0.6, True), QColor(255, 255, 255))]
                heights, width = measure(lines, int(W * 0.3))
                w = width + 2 * pad
                draw_block(p, W - w - 20, int(H * 0.13), w, lines, heights, pad, gap, QColor(30, 30, 30, 230),
                           QColor(255, 179, 0))
            return

        if self.region_flash:
            r = self._local(self.region_flash["rect"])
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QBrush(QColor(79, 195, 247)), 3, Qt.PenStyle.DashLine))
            p.drawRect(r)

        if self.strips:
            # gri şerit; yazının tam üstündeyse İngilizcesi görünmesin diye tam opak
            strip_bg = QColor(34, 35, 38, 255 if self.cfg.get("screen.strip_over", True) else max(alpha, 215))
            for strip in self.strips:
                r = strip["rect"]
                draw_block(p, r.x(), r.y(), r.width(), strip["lines"], strip["heights"], strip["pad"], 0,
                           strip_bg, radius=5, min_h=r.height())
            lay = (self.prev_line or {}).get("layout")
            if lay:   # önceki diyalog satırı: soluk
                r = lay["rect"]
                draw_block(p, r.x(), r.y(), r.width(), lay["lines"], lay["heights"], lay["pad"], 0,
                           QColor(34, 35, 38, 160), radius=5)

        if self.toast:
            lines = [Line(self.toast["text"], make_font(base * 0.6, True), QColor(255, 255, 255))]
            heights, width = measure(lines, int(W * 0.35))
            w = width + 2 * pad
            draw_block(p, W - w - 20, 20, w, lines, heights, pad, gap, QColor(30, 30, 30, alpha),
                       QColor(120, 144, 156))


class RegionSelector(QWidget):
    """Oyun ekranının üstünde fareyle dikdörtgen alan seçtirir."""

    selected = Signal(int, int, int, int)   # ekran koordinatları (fiziksel piksel)
    cancelled = Signal()

    def __init__(self, screen, prompt: str = "Çevrilecek alanı fareyle seçin"):
        super().__init__(None, Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.Tool)
        self.prompt = prompt
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self._geo = QRect(screen.geometry())
        self._dpr = screen_dpr(screen)
        self.setGeometry(self._geo)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._start = None
        self._end = None
        self._done = False

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        hwnd = int(self.winId())
        winutil.exclude_from_capture(hwnd)
        winutil.set_topmost(hwnd)
        self.raise_()
        self.activateWindow()
        self.setFocus()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        try:
            p.fillRect(self.rect(), QColor(0, 0, 0, 110))
            if self._start is not None and self._end is not None:
                r = QRect(self._start, self._end).normalized()
                p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
                p.fillRect(r, QColor(0, 0, 0, 10))  # tam şeffaf olmasın: fare olayları gelmeye devam etsin
                p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
                p.setPen(QPen(QBrush(QColor(79, 195, 247)), 2))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRect(r)
            p.setFont(make_font(max(18, self.height() // 40), True))
            p.setPen(QColor(255, 255, 255))
            p.drawText(QRect(0, int(self.height() * 0.04), self.width(), self.height() // 8), WRAP_CENTER,
                       self.prompt + "  •  Esc ya da sağ tık: iptal")
        finally:
            p.end()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._start = event.position().toPoint()
            self._end = self._start
            self.update()
        elif event.button() == Qt.MouseButton.RightButton:
            self._cancel()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._start is not None:
            self._end = event.position().toPoint()
            self.update()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.MouseButton.LeftButton or self._start is None:
            return
        self._end = event.position().toPoint()
        r = QRect(self._start, self._end).normalized()
        if r.width() < 12 or r.height() < 8:
            self._start = self._end = None
            self.update()
            return
        self._done = True
        d = self._dpr or 1.0
        self.selected.emit(self._geo.x() + round(r.x() * d), self._geo.y() + round(r.y() * d),
                           round(r.width() * d), round(r.height() * d))
        self.close()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        key = event.key()
        try:
            is_escape = key == Qt.Key.Key_Escape or _fv(key) == _fv(Qt.Key.Key_Escape)
        except Exception:
            is_escape = False
        if is_escape:
            self._cancel()

    def _cancel(self) -> None:
        if not self._done:
            self._done = True
            self.cancelled.emit()
        self.close()

    def closeEvent(self, event) -> None:  # noqa: N802
        if not self._done:
            self._done = True
            self.cancelled.emit()
        super().closeEvent(event)
