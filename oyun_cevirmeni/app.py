"""Uygulamanın beyni: pencereler, ekran okuma, çeviri ve kısayolları birbirine bağlar."""
from __future__ import annotations

import copy
import logging
import logging.handlers
import os
import sys
import threading
import time

# Koordinatlar fiziksel piksel olsun (ekran görüntüsü ve Windows API ile aynı sistem).
os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "0")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")

from PySide6.QtCore import QObject, QTimer, Signal  # noqa: E402
from PySide6.QtGui import QGuiApplication, QIcon  # noqa: E402
from PySide6.QtWidgets import QApplication, QFileDialog  # noqa: E402

from . import (__version__, deneme_paketi, deney, edition, guncelle, guncelle_ag, kisayol, onde,  # noqa: E402
               oyun_sozlugu, tanilama, winutil)
from .config import (APP_DIR, FRESH_NOTE, LOG_PATH, Config, backup_user_files, fresh_start, migrate,  # noqa: E402
                     ignored_regions, startup_warnings)
from .control_window import HotkeyDialog, SettingsWindow, apply_dark_theme  # noqa: E402
from .hotkeys import ACTIONS, HotkeyPoller, check_hotkey, normalize, pretty_hotkey  # noqa: E402
from .overlay import OverlayWindow, RegionSelector, screen_physical_rect  # noqa: E402
from .screen_ocr import ScreenGrabber, ScreenWorker  # noqa: E402
from .side_window import MiniWindow  # noqa: E402
from .fps_rehberi import GuideWindow  # noqa: E402
from .sozluk_penceresi import GlossaryWindow  # noqa: E402
from .performans import REPORT_FILE, PerfMonitor  # noqa: E402
from .translator import Translator  # noqa: E402

log = logging.getLogger("oyun_cevirmeni")

# Windows pencere çerçevesinin yaklaşık payı (kenarlar, başlık çubuğu): pencere ekrana tam sığsın
FRAME_W, FRAME_H = 16, 40


class FoundNames:
    """Sözlük penceresinin "Programın buldukları" bölümü için: programın oyunlarda bulduğu adlar (bkz.
    ad_bul.py; nesne ekran işçisindedir) ve "program kendisi bulsun" ayarı."""

    def __init__(self, app):
        self.app = app

    def enabled(self) -> bool:
        return bool(self.app.cfg.get("translator.auto_names", True))

    def set_enabled(self, on: bool) -> None:
        self.app.cfg.set("translator.auto_names", bool(on))
        log.info("Oyundaki adları kendiliğinden bulma: %s", "açık" if on else "kapalı")

    def _finder(self):
        get = getattr(self.app.screen_worker, "name_finder", None)
        return get() if callable(get) else None

    def listing(self) -> list:
        finder = self._finder()
        return finder.listing() if finder is not None else []

    def current(self) -> str:
        get = getattr(self.app.screen_worker, "current_game", None)
        return str(get() or "") if callable(get) else ""

    def set_on(self, key: str, name: str, on: bool) -> bool:
        finder = self._finder()
        return bool(finder is not None and finder.set_on(key, name, on))


class Bridge(QObject):
    """Arka plan iş parçacıklarından arayüze güvenli sinyal köprüsü."""
    entry = Signal(str, str, str, str)           # tür, etiket, orijinal, çeviri
    status = Signal(str, str, str)               # anahtar, metin, seviye
    toast = Signal(str)
    hotkey = Signal(str, bool)
    ocr_languages = Signal(object, str)
    screen_blocks = Signal(object, object, bool)  # alan, şeritlerin öbekleri, canlı mı
    translation_event = Signal(str, str)         # çeviri motorunun haberi (metin, seviye)
    away = Signal(str)                           # canlı çeviri bekliyor: öndeki programın adı ("": yeniden sürüyor)
    probe = Signal(object, str, object)          # FPS deneyi: çeviri penceresi (açık mı, etiket, gizli mi)
    experiment_done = Signal(object, bool)       # FPS deneyi bitti (adımların ölçüleri, yarıda mı kaldı)
    package_done = Signal(str, str, object)      # deneme paketi hazır (dosya, hata, sayılar)
    update_checked = Signal(object, str, bool)   # GitHub'a bakıldı (yayındaki sürüm, hata, sessiz mi)
    update_progress = Signal(int, int)           # ... indirme ilerliyor (inen bayt, toplam)
    update_downloaded = Signal(object, str)      # ... indirme bitti (denetlenmiş paket, hata)


class App(QObject):
    # QObject olması önemli: arka plan iş parçacıklarından gelen sinyaller (kısayollar, pano, durum)
    # bu nesnenin metotlarına arayüz iş parçacığında, sırayla teslim edilir.
    def __init__(self, qapp: QApplication):
        super().__init__()
        self.qapp = qapp
        self.cfg = Config()
        # sürüm değiştiyse ayarlar ve çeviri belleği, yeni sürüm onlara dokunmadan önce yedeklenir
        self._backup_folder = backup_user_files(self.cfg, __version__)
        # "Güncellerken ayarlarımı koru" kapatılmışsa yeni sürüm başlangıç ayarlarıyla açılır (eskisi yedekte)
        self._fresh_start = fresh_start(self.cfg, self._backup_folder)
        self._packaging = False
        self._live_starts = 0          # bu oturumda canlı çeviri kaç kez açıldı (deneme paketi söyler)
        self._experiments = 0          # ... FPS deneyi kaç kez başlatıldı
        self._update_offer = None           # seçilen güncelleme zip'i (bkz. pick_update)
        self._release = None                # GitHub'da bulunan yeni sürüm (bkz. check_update)
        self._update_work = False           # ... denetleme ya da indirme sürüyor
        self._dedupe_hotkeys()
        self._migration_notes = migrate(self.cfg)
        # Otomatik tanılama: ekran sayısı, Windows ve ekran kartına göre en iyi ayarlar (pencereler kurulmadan önce)
        self.diagnosis = tanilama.diagnose(len(QGuiApplication.screens()))
        self._auto_changed, self._auto_notes, self._auto_applied = tanilama.apply(self.cfg, self.diagnosis)
        self.bridge = Bridge()
        self.translator = Translator(self.cfg)
        self.translator.on_status = lambda t, lvl="info": self.bridge.status.emit("ceviri", t, lvl)
        self.translator.on_event = lambda t, lvl="info": self.bridge.translation_event.emit(t, lvl)
        self._stop = threading.Event()
        self._statuses: dict[str, tuple[str, str]] = {}
        self._geo_gen = 0                 # yan pencerenin yeri/boyutu değişince biraz sonra kaydedilir
        self._mini_ready = False
        self._selector: RegionSelector | None = None
        self._experiment: deney.Experiment | None = None      # FPS deneyi sürüyorsa (bkz. toggle_experiment)
        self._experiment_note_t = 0.0
        self._experiment_started_t = 0.0
        self._prev_foreground = 0

        self.overlay = OverlayWindow(self.cfg)
        self.mini = MiniWindow(self.cfg)
        self.settings = SettingsWindow(self.cfg)
        self.glossary: GlossaryWindow | None = None      # oyun sözlüğü penceresi (ilk açılışta kurulur)
        self.fps_guide: GuideWindow | None = None         # "FPS deneyi nasıl yapılır?" penceresi
        self.screen_worker = ScreenWorker(
            self.cfg, self.translator,
            on_status=lambda t, lvl="info": self.bridge.status.emit("ocr", t, lvl),
            on_ready=lambda installed, cur: self.bridge.ocr_languages.emit(installed, cur),
            on_blocks=self._on_screen_blocks,
        )
        self.screen_worker.on_away = lambda name: self.bridge.away.emit(name or "")
        self._away = ""                # canlı çeviri bekliyorsa: öndeki programın adı (ya da onde.REASONS'tan neden)
        self._away_told: set[str] = set()   # beklemenin ne olduğu yan pencerede (her türü için) bir kez anlatılır
        self.hotkeys = HotkeyPoller(on_change=lambda name, down: self.bridge.hotkey.emit(name, down),
                                    on_warning=lambda text: self.bridge.entry.emit("info", "", "", text))
        # Performans raporu: çevrim içi / çevrim dışı çeviri ayrı ayrı ölçülür (performans_raporu.txt)
        self.perf = PerfMonitor(
            context=self._perf_context, translator=self.translator.perf_snapshot,
            screen=self.screen_worker.perf_snapshot, frames=self.screen_worker.grabber.frame_counters,
            path=LOG_PATH.with_name(REPORT_FILE), header=self._perf_header,
            helper=lambda: self.screen_worker.grabber.wgc_pid())   # (ölçülürken sorulur: yoksa o ölçüm olmaz)
        self._perf_timer = QTimer(self)
        self._perf_timer.timeout.connect(self._update_perf_summary)
        self._connect()

    # --- bağlantılar ----------------------------------------------------------------
    def _connect(self) -> None:
        b = self.bridge
        b.screen_blocks.connect(self.overlay.show_strips)
        b.entry.connect(self._on_entry)
        b.status.connect(self._on_status)
        b.translation_event.connect(self._on_translation_event)
        b.away.connect(self._on_away)
        b.toast.connect(self.overlay.show_toast)
        b.probe.connect(self.overlay.set_probe)
        b.experiment_done.connect(self._on_experiment_done)
        b.package_done.connect(self._on_package_done)
        b.update_checked.connect(self._on_update_checked)
        b.update_progress.connect(self._on_update_progress)
        b.update_downloaded.connect(self._on_update_downloaded)
        b.hotkey.connect(self.on_hotkey)
        b.ocr_languages.connect(self.settings.set_ocr_languages)

        m = self.mini
        m.open_settings.connect(self.show_settings)
        m.live_clicked.connect(self.toggle_live)
        m.open_hotkeys.connect(self.show_hotkey_settings)
        m.copy_requested.connect(self._copy_requested)
        m.closing.connect(self.shutdown)
        m.geometry_changed.connect(self._on_mini_geometry)

        s = self.settings
        s.feature_toggled.connect(self.on_feature)
        s.ocr_lang_changed.connect(self._on_ocr_lang)
        s.game_screen_changed.connect(self._on_game_screen)
        s.font_size_changed.connect(self._on_font_size)
        s.hotkey_record_requested.connect(self.record_hotkey)
        s.hotkey_clear_requested.connect(self.clear_hotkey)
        s.hotkey_strip_changed.connect(self._on_strip_edge)
        s.translation_mode_changed.connect(self._on_translation_mode)
        s.perf_report_clicked.connect(self.open_perf_report)
        s.perf_reset_clicked.connect(self._reset_perf)
        s.fps_experiment_clicked.connect(self.toggle_experiment)
        s.fps_guide_clicked.connect(self.open_fps_guide)
        s.rediagnose_clicked.connect(self.rediagnose)
        s.glossary_open_clicked.connect(self.open_glossary)
        s.test_package_clicked.connect(self.make_test_package)
        s.update_pick_clicked.connect(self.pick_update)
        s.update_apply_clicked.connect(self.apply_update)
        s.update_cancel_clicked.connect(self.cancel_update)
        s.update_check_clicked.connect(self.check_update)
        s.update_download_clicked.connect(self.download_update)
        s.clear_region_clicked.connect(self.clear_region)
        s.select_region_clicked.connect(lambda: self.select_region())
        s.ignore_region_clicked.connect(self.select_ignored)
        s.clear_ignored_clicked.connect(self.clear_ignored)
        s.translate_region_clicked.connect(self.translate_region_once)
        s.copy_requested.connect(self._copy_requested)

    # --- başlangıç --------------------------------------------------------------------
    def start(self) -> None:
        if self.cfg.get("perf.low_priority", True):
            winutil.set_low_process_priority()
            # Ekran kartı önceliği "normalin altı": oyun önce gelsin. Kapatmak için: "perf" > "low_gpu_priority": false.
            if self.cfg.get("perf.low_gpu_priority", True):
                gpu = winutil.set_low_gpu_priority()
                log.info("Ekran kartı önceliği: %s", "normalin altı (oyunun işleri önce)" if gpu else "değiştirilemedi")
        log.info("Kurulum yeri: %s", tanilama.install_kind(APP_DIR))
        if self.cfg.get("features.live_screen"):   # canlı çeviri her açılışta kapalı başlar
            self.cfg.set("features.live_screen", False)
            self.settings.set_checked("features.live_screen", False)
        screens = QGuiApplication.screens()
        game_idx = self._game_screen_index()
        self.settings.set_screens([self._screen_label(i, s) for i, s in enumerate(screens)], game_idx)
        self.overlay.set_screen(screens[game_idx])
        self.overlay.set_enabled(bool(self.cfg.get("features.overlay", True)))
        panel = next((s for i, s in enumerate(screens) if i != game_idx), screens[game_idx])
        self._place_mini(panel)
        self.mini.show()
        self._mini_ready = True
        self.settings.set_diagnosis(tanilama.report_lines(self.diagnosis), self._auto_notes)
        if self._auto_applied:   # ilk açılış ya da donanım değişti: seçilen kurulumu yan pencerede de söyle
            for note in self._auto_notes:
                self.mini.add_line("info", "OTOMATİK AYAR", "", note)
        for note in self._migration_notes:
            self.mini.add_line("info", "YENİ", "", note)
        if self._backup_folder is not None:
            self.mini.add_line("info", "YEDEK", "", "Program güncellendi: ayarlarınız ve çeviri belleğiniz "
                                                    f"'{self._backup_folder.parent.name}\\{self._backup_folder.name}' "
                                                    "klasörüne kopyalandı.")
        if self._fresh_start:
            self.mini.add_line("info", "AYARLAR", "", FRESH_NOTE.format(
                f"{self._backup_folder.parent.name}\\{self._backup_folder.name}"))
        if not self.cfg.get("ui.first_run_done"):
            self.cfg.set("ui.first_run_done", True)
            self.show_settings()

        self.hotkeys.set_bindings(self._bindings())
        self.hotkeys.start()
        self.screen_worker.start()
        # Çeviri: çevrim dışı kipte model yüklenir; çevrim içi kipte, internet kesilince kullanılmak üzere model
        # (yoksa) arka planda indirilir
        self.bridge.status.emit("ceviri", *self.translator.describe())
        self.translator.prepare()
        if self.cfg.get("perf.monitor", True):
            self.perf.start()
            self._perf_timer.start(5000)
        else:
            self.settings.set_perf_summary("ölçüm kapalı (ayarlar dosyasında perf.monitor: false)")
        kisayol.ensure_once(self.cfg, APP_DIR)     # klasörde ve Başlat menüsünde simgeli kısayol (bir kez)
        if guncelle_ag.enabled():                  # yeni sürüm var mı: her açılışta bir kez, açılış bittikten sonra
            QTimer.singleShot(AUTO_CHECK_AFTER_MS, self.auto_check_update)
        self._refresh_mini_status()

        live_key = pretty_hotkey(self.cfg.get("hotkeys.toggle_live_screen"))
        region_key = pretty_hotkey(self.cfg.get("hotkeys.translate_region"))
        if not self.mini.strip_visible():   # şerit açıkken kısayollar zaten pencerenin kenarında yazıyor
            self.mini.add_line("info", "BİLGİ", "", f"{live_key}: canlı çeviri · {region_key}: ekrandaki yazıları şimdi "
                                                    "çevir")
        for text in startup_warnings(self.cfg):     # en sonda: pencerede görünen son satır uyarı olsun
            self.mini.add_line("warn", "UYARI", "", text)
        self.bridge.toast.emit(f"{edition.NAME} açık · {live_key}: canlı çeviri")

    def _place_mini(self, panel) -> None:
        area = panel.availableGeometry()
        sw, sh = min(860, area.width() - 80), min(800, area.height() - 80)
        self.settings.resize(sw, sh)
        self.settings.move(area.x() + (area.width() - sw) // 2, area.y() + (area.height() - sh) // 2)
        geo = self.cfg.get("ui.mini_geometry")
        if isinstance(geo, list) and len(geo) == 4 and self._on_some_screen(geo):
            x, y, w, h = (int(v) for v in geo)
            screen = self._screen_at(x + w // 2, y + 15)
            if screen is not None:
                area = screen.availableGeometry()
        else:   # ilk açılış: geniş, son çeviriler rahat okunacak kadar yüksek (sonra yeri ve boyutu hatırlanır)
            w = max(min(1200, area.width() - 80), min(320, area.width()))
            h = max(self.mini.sizeHint().height(), min(640, area.height() - 80))
            x, y = area.x() + 40, area.y() + 40
        # Pencere (çerçevesiyle) bulunduğu ekrana sığsın: dikey yan ekran ya da eski sürümden kalan geniş boyut
        w = max(1, min(w, area.width() - FRAME_W))
        x = min(max(x, area.x()), area.x() + area.width() - w - FRAME_W)
        if not h:
            h = self.mini.sizeHint().height()
        h = max(1, min(h, area.height() - FRAME_H))
        y = min(max(y, area.y()), area.y() + area.height() - h - FRAME_H)
        self.mini.move(x, y)
        self.mini.resize(w, h)

    def _on_mini_geometry(self) -> None:
        """Yan pencere taşındı ya da boyutu değişti: durulunca kaydedilir. Program düzgün kapanmasa da (bilgisayar
        kapandı, pencere zorla kapatıldı) bir sonraki açılışta aynı yerde ve boyutta açılır."""
        if not self._mini_ready or self._stop.is_set():
            return
        self._geo_gen += 1
        gen = self._geo_gen
        QTimer.singleShot(1500, lambda: self._save_mini_geometry(gen))

    def _save_mini_geometry(self, gen: int | None = None) -> None:
        if gen is not None and gen != self._geo_gen:
            return                                   # bu arada yine değişti: sonuncusu kaydeder
        try:
            if self.mini.isMinimized() or self.mini.isMaximized():
                return
            p, g = self.mini.pos(), self.mini.geometry()
            geo = [p.x(), p.y(), g.width(), g.height()]
        except Exception:
            return
        if geo != self.cfg.get("ui.mini_geometry"):
            self.cfg.set("ui.mini_geometry", geo)

    @staticmethod
    def _screen_at(cx: int, cy: int):
        for s in QGuiApplication.screens():
            g = s.geometry()
            if g.x() <= cx < g.x() + g.width() and g.y() <= cy < g.y() + g.height():
                return s
        return None

    @classmethod
    def _on_some_screen(cls, geo) -> bool:
        x, y, w, _h = geo
        return cls._screen_at(x + w // 2, y + 15) is not None

    def show_settings(self) -> None:
        self._fit_settings()
        self.settings.show()
        try:
            self.settings.raise_()
            self.settings.activateWindow()
        except Exception:
            pass

    def _fit_settings(self) -> None:
        self._fit_window(self.settings)

    def _fit_window(self, win) -> None:
        """Pencere (ayarlar, oyun sözlüğü) açıldığı ekrana sığsın (dikey yan ekranda yandan ve alttan taşıyordu): yan
        pencerenin bulunduğu ekranın boş alanına göre küçültülür ve içine taşınır; sığmayan sayfa kaydırılır."""
        try:
            g = self.mini.geometry()
            scr = self._screen_at(g.x() + g.width() // 2, g.y() + g.height() // 2) or QGuiApplication.primaryScreen()
            area = scr.availableGeometry()
            frame_w, frame_h = 16, 48                      # pencere çerçevesi ve başlık çubuğu
            w = max(320, min(win.width(), area.width() - frame_w - 8))
            h = max(300, min(win.height(), area.height() - frame_h - 8))
            if (w, h) != (win.width(), win.height()):
                win.resize(w, h)
            x = min(max(win.x(), area.x() + 4), area.x() + area.width() - w - frame_w)
            y = min(max(win.y(), area.y() + 4), area.y() + area.height() - h - frame_h)
            if not win.isVisible():                        # ilk açılış: ekranın ortasına
                x = area.x() + max(4, (area.width() - w - frame_w) // 2)
                y = area.y() + max(4, (area.height() - h - frame_h) // 2)
            win.move(max(area.x(), x), max(area.y(), y))
        except Exception:
            log.debug("Pencere yerleştirilemedi", exc_info=True)

    def show_hotkey_settings(self) -> None:
        """Yan penceredeki kısayol şeridinin 'değiştir' bağlantısı: ayarları Kısayollar sekmesinde açar."""
        self.settings.show_tab("keys")
        self.show_settings()

    def _game_screen_index(self) -> int:
        screens = QGuiApplication.screens()
        try:
            idx = int(self.cfg.get("screen_index", -1))
        except (TypeError, ValueError):
            idx = -1
        if 0 <= idx < len(screens):
            return idx
        primary = QGuiApplication.primaryScreen()
        if primary is not None:
            for i, s in enumerate(screens):
                if s is primary or s.name() == primary.name():
                    return i
        return 0

    def _game_screen(self):
        return QGuiApplication.screens()[self._game_screen_index()]

    @staticmethod
    def _screen_label(i: int, screen) -> str:
        g = screen.geometry()
        primary = QGuiApplication.primaryScreen()
        tag = " (ana ekran)" if primary is not None and screen.name() == primary.name() else ""
        return f"Ekran {i + 1}: {g.width()}×{g.height()}{tag}"

    # --- çeviri kipi ve performans raporu ---------------------------------------------------------
    def _on_translation_mode(self, mode: str) -> None:
        """Ayarlardan "Çevrim içi" / "Hızlı" / "Çevrim dışı" seçildi."""
        mode = mode if mode in ("offline", "fast") else "online"
        if mode == self.translator.mode_name():
            return
        self.translator.set_mode(mode)          # (model gerekirse arka planda indirilip yüklenir)
        self.settings.select_translation_mode(mode)
        text = {"offline": "Çeviri: ÇEVRİM DIŞI (bilgisayarda). Model hazır olana kadar çevrim içi çevrilir.",
                "fast": "Çeviri: HIZLI. Yeni yazı önce bilgisayardaki modelle gösterilir, Google'ın çevirisi gelince "
                        "yerine geçer. Model hazır olana kadar yalnızca çevrim içi çevrilir.",
                "online": "Çeviri: ÇEVRİM İÇİ (Google). İnternet kesilirse çevrim dışına geçer."}[mode]
        self.mini.add_line("info", "ÇEVİRİ", "", text)
        self.bridge.toast.emit({"offline": "Çeviri: çevrim dışı", "fast": "Çeviri: hızlı",
                                "online": "Çeviri: çevrim içi"}[mode])
        log.info("Çeviri kipi: %s", mode)

    def _perf_context(self) -> dict:
        return {"kip": self.translator.mode_name(), "ekran": bool(self.cfg.get("features.live_screen")),
                "deney": self._experiment is not None}     # (deneyin ölçümleri rapora karışmaz)

    def _perf_header(self) -> list[str]:
        """Raporun başına yazılan satırlar. Her biri ayrı denenir: biri alınamazsa ötekiler yine yazılır."""
        from . import __version__
        lines = [f"Sürüm: {__version__} ({edition.NAME})"]

        def computer() -> list[str]:
            return [f"Bilgisayar: {line}" for line in tanilama.report_lines(self.diagnosis)]

        def translation() -> list[str]:
            text, _level = self.translator.describe()
            offline = self.translator.offline
            out = [f"Çeviri: {text}", f"Çevrim dışı model: {offline.describe()}"]
            test = getattr(offline, "self_test", None)
            if test:                              # model yüklenirken yapılan deneme çevirisi
                out.append(f"Çevrim dışı deneme: \"Hello, how are you?\" → \"{test[0]}\" ({test[1]:.0f} ms)")
            return out

        def capture() -> list[str]:
            grabber = self.screen_worker.grabber
            try:
                from importlib.metadata import version
                dxcam = f" · dxcam {version('dxcam')}"
            except Exception:
                dxcam = ""
            wgc = ""
            if getattr(grabber, "wgc_off", ""):
                wgc = f" · WGC kullanılamadı ({grabber.wgc_off}): eski yöntem"
            elif getattr(grabber, "wgc_text", "") and grabber.last_backend == "WGC":
                wgc = f" ({grabber.wgc_text})"
            return [f"Ekran yakalama: {grabber.last_backend or 'henüz kullanılmadı'}{dxcam}{wgc}"
                    + (" · kare elde tutma açık (deneysel)" if getattr(grabber, "hold", False) else "")
                    + ("" if grabber.frames_supported is not False or grabber.last_backend == "WGC"
                       else " (bu dxcam sürümü kare sayısını bildirmiyor: ekrana gelen kare ölçülemez)")]

        for part in (computer, translation, capture):
            try:
                lines += part()
            except Exception:
                log.debug("Rapor başlığının bir bölümü alınamadı: %s", part.__name__, exc_info=True)
        return lines

    def _update_perf_summary(self) -> None:
        try:
            if self.settings.isVisible():
                self.settings.set_perf_summary(self.perf.summary())
        except Exception:
            log.debug("Performans özeti güncellenemedi", exc_info=True)

    # --- canlı çeviri düğmesi, oyun sözlüğü, deneme paketi ------------------------------------------------------------
    def toggle_live(self) -> None:
        """Yan penceredeki "Canlı çeviri: Açık/Kapalı" düğmesi (kısayoluyla aynı işi yapar)."""
        if self._experiment_blocks():
            return
        self.set_feature("features.live_screen", not self.cfg.get("features.live_screen"))

    def open_glossary(self) -> None:
        """Oyun sözlüğü penceresini açar (Ayarlar > Çeviri > "Sözlüğü düzenle"): satırlar orada, kutulara yazılarak
        eklenir ve değiştirilir. Pencere, yan pencerenin durduğu ekranda açılır."""
        if self.glossary is None:
            user = self.cfg.path.with_name(oyun_sozlugu.GameGlossary.USER_FILE)
            self.glossary = GlossaryWindow(oyun_sozlugu.SHIPPED_FILE, str(user), names=FoundNames(self))
            self.glossary.open_file_clicked.connect(self.open_glossary_file)
            self.glossary.changed.connect(lambda: log.info("Oyun sözlüğü pencereden değiştirildi"))
        self._fit_window(self.glossary)
        self.glossary.show()
        try:
            self.glossary.raise_()
            self.glossary.activateWindow()
        except Exception:
            pass

    def open_fps_guide(self) -> None:
        """"FPS deneyi nasıl yapılır?" penceresi (Ayarlar > Bilgisayar > "Nasıl yapılır?"); yan pencerenin
        ekranında açılır. Oradaki "Başlat" deneyi başlatır (sürüyorsa bir şey yapmaz: durdurmak ayarlardaki düğmeyle)."""
        if self.fps_guide is None:
            self.fps_guide = GuideWindow()
            self.fps_guide.start_clicked.connect(self._start_experiment_from_guide)
        self.fps_guide.set_running(self._experiment is not None)
        self._fit_window(self.fps_guide)
        self.fps_guide.show()
        try:
            self.fps_guide.raise_()
            self.fps_guide.activateWindow()
        except Exception:
            pass

    def _start_experiment_from_guide(self) -> None:
        if self._experiment is None:
            self.toggle_experiment()

    def open_glossary_file(self) -> None:
        """Kullanıcının oyun sözlüğü dosyasını (yoksa açıklamalı boş hâliyle oluşturup) Not Defteri'nde açar: çok
        sayıda satırı bir kerede yapıştırmak isteyen için (sözlük penceresindeki "Dosyayı aç")."""
        user = self.cfg.path.with_name(oyun_sozlugu.GameGlossary.USER_FILE)
        path = oyun_sozlugu.GameGlossary(None, str(user)).ensure_user_file()
        if path is None:
            self.mini.add_line("error", "HATA", "", f"Oyun sözlüğü dosyası oluşturulamadı: {user}")
            return
        self.mini.add_line("info", "SÖZLÜK", "", (
            f"Oyun sözlüğü açıldı ({user.name}). Her satır bir girdi: çevrilmeyecek ad (Mudtooth) ya da "
            "\"İngilizce = Türkçe\" (Relic = Kalıntı). Kaydedince program birkaç saniye içinde yeniden okur."))
        winutil.open_folder(path)

    # --- güncelleme programın içinden (bkz. guncelle.py) ---
    def _ask_update_file(self) -> str:
        """Dosya seçme penceresi: indirilen sürüm zip'i ("" = vazgeçildi)."""
        start = os.path.join(os.path.expanduser("~"), "Downloads")
        path, _filter = QFileDialog.getOpenFileName(self.settings, f"{edition.NAME} — güncelleme dosyasını seçin",
                                                    start if os.path.isdir(start) else "", "Sürüm paketi (*.zip)")
        return str(path or "")

    def pick_update(self) -> None:
        path = self._ask_update_file()
        if not path:
            return
        self._update_offer = None
        try:
            offer = guncelle.inspect(path, __version__)
        except guncelle.UpdateError as exc:
            self.settings.set_update_offer(str(exc), False)
            return
        except Exception:
            log.exception("Güncelleme dosyası incelenemedi")
            self.settings.set_update_offer("Bu dosya incelenemedi (ayrıntı günlükte).", False)
            return
        self._update_offer = offer
        log.info("Güncelleme dosyası seçildi: sürüm %s (kurulu %s, %s; %d dosya)", offer.version, offer.current,
                 offer.relation, len(offer.files))
        self.settings.set_update_offer(guncelle.describe(offer), True)

    def cancel_update(self) -> None:
        self._update_offer = None
        self.settings.set_update_offer("", False)
        guncelle_ag.clear_downloads(APP_DIR)          # indirilmiş paket de gitsin
        if self._release is not None:                 # ... bulunan sürüm yeniden indirilebilir
            self.settings.set_update_release(guncelle_ag.describe(self._release, __version__), True)

    # --- yeni sürümü GitHub'dan denetleme ve indirme (bkz. guncelle_ag.py) ---
    def auto_check_update(self) -> bool:
        """Her açılıştan bir süre sonra: seçenek açıksa sessizce bakar. True: bakılıyor."""
        if not guncelle_ag.automatic(self.cfg) or self._update_work:
            return False
        self._start_update_check(quiet=True)
        return True

    def check_update(self) -> None:
        """Ayarlar'daki düğme."""
        if self._update_work or not guncelle_ag.enabled():
            return
        self.settings.set_update_busy()
        self.settings.set_update_progress("Yeni sürüm denetleniyor…")
        self._start_update_check(quiet=False)

    def _start_update_check(self, quiet: bool) -> None:
        self._update_work = True

        def work() -> None:
            release, error = None, ""
            try:
                release = guncelle_ag.latest()
            except guncelle.UpdateError as exc:
                error = str(exc)
            except Exception:  # noqa: BLE001
                log.exception("Güncelleme denetlenemedi")
                error = "Güncelleme denetlenemedi (ayrıntı günlükte)."
            self.bridge.update_checked.emit(release, error, quiet)

        threading.Thread(target=work, name="guncelleme-bak", daemon=True).start()

    def _on_update_checked(self, release, error: str, quiet: bool) -> None:
        try:
            self._show_update_check(release, error, quiet)
        finally:
            self._update_work = False                  # (en sonda: pencere yazıları yerine oturduktan sonra)

    def _show_update_check(self, release, error: str, quiet: bool) -> None:
        if not quiet:
            self.settings.set_update_busy(False)
        if error:
            log.info("Güncelleme denetlenemedi: %s", error)
            if not quiet:
                self.settings.set_update_release(error, False)
            return
        if release is None or not guncelle_ag.newer(release, __version__):
            log.info("Güncelleme denetlendi: yeni sürüm yok (yayında %s, kurulu %s)",
                     getattr(release, "version", "?"), __version__)
            self._release = None
            if not quiet:
                self.settings.set_update_release(f"Program güncel: kurulu sürüm {__version__}, yayındaki "
                                                 f"{getattr(release, 'version', '?')}.", False)
            return
        log.info("Yeni sürüm var: %s (kurulu %s)", release.version, __version__)
        self._release = release
        if self._update_offer is None:                 # (elle seçilmiş bir paket bekliyorsa onun yazısı kalır)
            self.settings.set_update_release(guncelle_ag.describe(release, __version__), True)
        if quiet:
            self.mini.add_line("info", "GÜNCELLEME", "", f"Yeni sürüm var: {release.version}. Ayarlar > Bilgisayar > "
                                                         "Güncelleme'den indirip kurabilirsiniz.")

    def download_update(self) -> None:
        release = self._release
        if release is None or self._update_work:
            return
        self._update_work = True
        self._update_offer = None
        self.settings.set_update_busy()
        self.settings.set_update_progress(f"Sürüm {release.version} indiriliyor…")

        def work() -> None:
            offer, error = None, ""
            try:
                path = guncelle_ag.download(release, APP_DIR, progress=self.bridge.update_progress.emit)
                offer = guncelle.inspect(path, __version__)
            except guncelle.UpdateError as exc:
                error = str(exc)
            except Exception:  # noqa: BLE001
                log.exception("Yeni sürüm indirilemedi")
                error = "Yeni sürüm indirilemedi (ayrıntı günlükte)."
            self.bridge.update_downloaded.emit(offer, error)

        threading.Thread(target=work, name="guncelleme-indir", daemon=True).start()

    def _on_update_progress(self, got: int, total: int) -> None:
        if self._update_work and self._release is not None and total > 0:
            self.settings.set_update_progress(f"Sürüm {self._release.version} indiriliyor… "
                                              f"%{min(100, got * 100 // total)}")

    def _on_update_downloaded(self, offer, error: str) -> None:
        try:
            self._show_update_download(offer, error)
        finally:
            self._update_work = False

    def _show_update_download(self, offer, error: str) -> None:
        self.settings.set_update_busy(False)
        if error or offer is None:
            log.info("Yeni sürüm indirilemedi: %s", error)
            guncelle_ag.clear_downloads(APP_DIR)
            self.settings.set_update_release(error or "Yeni sürüm indirilemedi.", self._release is not None)
            return
        self._update_offer = offer
        log.info("Yeni sürüm indirildi: %s (kurulu %s; %d dosya)", offer.version, offer.current, len(offer.files))
        self.settings.set_update_offer(guncelle.describe(offer), True)

    def apply_update(self) -> None:
        """Seçilen sürümün dosyalarını hazırlar, onları yerine koyacak ayrı süreci başlatır ve programı kapatır."""
        offer = self._update_offer
        if offer is None:
            return
        self.settings.set_update_busy()
        try:
            staged = guncelle.stage(offer, APP_DIR)
            guncelle.launch(APP_DIR, staged, os.getpid())
        except guncelle.UpdateError as exc:
            self._update_offer = None
            self.settings.set_update_offer(str(exc), False)
            self.settings.btn_update.setEnabled(True)
            return
        except Exception:
            log.exception("Güncelleme başlatılamadı")
            self._update_offer = None
            self.settings.set_update_offer("Güncelleme başlatılamadı (ayrıntı günlükte). Program olduğu gibi duruyor.",
                                           False)
            self.settings.btn_update.setEnabled(True)
            return
        guncelle_ag.clear_downloads(APP_DIR)          # dosyalar çıkarıldı: indirilen zip gerekmez
        log.info("Güncelleme başlatıldı: %s → %s; program kapanıyor", offer.current, offer.version)
        self.settings.set_update_offer(f"{offer.version} kuruluyor: program kapanıp yeniden açılacak…", False)
        self.shutdown()

    def make_test_package(self) -> None:
        """Günlüğü, performans raporunu ve tanı kayıtlarını tek zip'te toplar (arka planda; bkz. deneme_paketi.py)."""
        if self._packaging:
            return
        self._packaging = True
        self.settings.set_package_busy(True)
        self.settings.set_package_status("")
        report = None
        try:
            report = self.perf.write_report()
            self.settings.set_perf_summary(self.perf.summary())
        except Exception:
            log.exception("Performans raporu yazılamadı (paket raporsuz hazırlanacak)")
        for handler in logging.getLogger().handlers:      # günlüğün son satırları da dosyada olsun
            try:
                handler.flush()
            except Exception:
                pass
        folder = self.cfg.path.parent
        settings = copy.deepcopy(self.cfg.data)
        log_path = folder / LOG_PATH.name
        notes = [f"Kurulum yeri: {tanilama.install_kind(APP_DIR)}",
                 ("Canlı çeviri bu oturumda HİÇ AÇILMADI (pakette çeviri kaydı yok)" if not self._live_starts
                  else f"Canlı çeviri bu oturumda {self._live_starts} kez açıldı"),
                 ("FPS deneyi bu oturumda yapılmadı" if not self._experiments
                  else f"FPS deneyi bu oturumda {self._experiments} kez başlatıldı")]
        log.info("Deneme paketi hazırlanıyor: %s", "; ".join(notes))

        def work() -> None:
            try:
                path, info = deneme_paketi.build(folder, settings, __version__, log_path=log_path, report_path=report,
                                                 notes=notes)
                self.bridge.package_done.emit(str(path), "", info)
            except Exception as exc:  # noqa: BLE001 — kullanıcıya söylenir
                log.exception("Deneme paketi hazırlanamadı")
                self.bridge.package_done.emit("", str(exc) or exc.__class__.__name__, None)

        threading.Thread(target=work, name="deneme-paketi", daemon=True).start()

    def _on_package_done(self, path: str, error: str, info) -> None:
        self._packaging = False
        self.settings.set_package_busy(False)
        if error or not path:
            text = f"Deneme paketi hazırlanamadı: {error}"
            self.settings.set_package_status(text)
            self.mini.add_line("error", "HATA", "", text)
            return
        info = info or {}
        name = os.path.basename(path)
        text = (f"Deneme paketi hazır: {name} ({int(info.get('dosya', 0))} dosya, "
                f"{float(info.get('bayt', 0)) / (1024 * 1024):.1f} MB). Bu tek dosyayı gönderin.")
        if info.get("alinmayan"):
            text += f" Tanı klasöründeki {int(info['alinmayan'])} eski dosya sığmadığı için alınmadı."
        if info.get("silinen"):
            text += f" (En yeni {deneme_paketi.KEEP} paket durur; {int(info['silinen'])} eski paket silindi.)"
        self.settings.set_package_status(text)
        self.mini.add_line("info", "PAKET", "", text)
        if not self._live_starts:
            # (canlı çeviri hiç açılmadan hazırlanan pakette incelenecek kayıt olmaz: kullanıcıya söylenir)
            live_key = pretty_hotkey(self.cfg.get("hotkeys.toggle_live_screen"))
            self.mini.add_line("info", "PAKET", "", (
                "DİKKAT: bu oturumda canlı çeviri hiç açılmadı; pakette çeviriyle ilgili kayıt yok. Çeviriyi denemek "
                f"için oyunda {live_key} ile canlı çeviriyi açın, biraz oynayın, sonra paketi yeniden hazırlayın. "
                "(Yalnızca FPS deneyi yaptıysanız paket bu hâliyle yeterlidir.)"))
        winutil.show_in_folder(path)

    def open_perf_report(self) -> None:
        """Raporu yazar ve açar (Not Defteri'nde)."""
        try:
            path = self.perf.write_report()
        except Exception as exc:
            log.exception("Performans raporu yazılamadı")
            self.mini.add_line("error", "HATA", "", f"Performans raporu yazılamadı: {exc}")
            return
        self.settings.set_perf_summary(self.perf.summary())
        if path is not None:
            self.mini.add_line("info", "RAPOR", "", f"Performans raporu yazıldı: {path}")
            winutil.open_folder(str(path))

    # --- FPS deneyi (deney.py) ----------------------------------------------------------------------------------
    def _experiment_blocks(self) -> bool:
        """FPS deneyi sürerken ekran çevirisi işlemleri yapılmaz (deneyin ölçtüğü durumu bozar ve aynı yakalama
        oturumunu paylaşır). Sürüyorsa True döner ve nedenini (en çok 5 saniyede bir) yan pencereye yazar."""
        if self._experiment is None:
            return False
        now = time.monotonic()
        if now - self._experiment_note_t > 5.0:
            self._experiment_note_t = now
            self.mini.add_line("info", "DENEY", "", "FPS deneyi sürüyor: ekran çevirisi deney bitince çalışır.")
        return True

    def _front_program(self) -> str:
        """Öndeki pencerenin program adı (performans ölçücüsünden; ölçücü henüz kurulmadıysa boş)."""
        system = getattr(self.perf, "system", None)
        front = system.foreground() if system is not None else None
        return str(front[1]) if front else ""

    def _experiment_grabber(self, kind: str):
        """Deneyin kullandığı ekran yakalayıcı: canlı çevirinin kullandığı sınıfın aynısı (aynı yol ölçülsün)."""
        if kind == "gdi":
            return ScreenGrabber("gdi")
        return ScreenGrabber("dxgi", hold=(kind == "dxgi_tut"))

    def toggle_experiment(self) -> None:
        """Ayarlar > Bilgisayar > "FPS deneyi": canlı çevirinin oyunun FPS'ini hangi parçasıyla düşürdüğünü ölçer (deney.py).
        Sürüyorsa durdurur."""
        if self._experiment is not None:
            if time.monotonic() - self._experiment_started_t < 1.5:
                return            # (çift tıklama: az önce başlayan deneyi durdurmasın)
            self._experiment.cancel.set()
            self.mini.add_line("info", "DENEY", "", "FPS deneyi durduruluyor…")
            return
        if self._stop.is_set():
            return
        if self.cfg.get("features.live_screen"):
            self.set_feature("features.live_screen", False)
        self.overlay.clear_strips()
        low = bool(self.cfg.get("perf.low_priority", True) and self.cfg.get("perf.low_gpu_priority", True))
        wgc = deney.wgc_available(APP_DIR)
        steps = deney.plan(wgc, low)
        try:
            step_s = float(self.cfg.get("deney.adim_s") or deney.STEP_S)
            countdown = int(self.cfg.get("deney.geri_sayim_s") or deney.COUNTDOWN_S)
        except (TypeError, ValueError):
            step_s, countdown = deney.STEP_S, deney.COUNTDOWN_S
        exp = deney.Experiment(
            rect=screen_physical_rect(self._game_screen()), steps=steps,
            show=lambda visible, label, excluded: self.bridge.probe.emit(visible, label, excluded),
            set_gpu_priority=winutil.set_gpu_priority, make_grabber=self._experiment_grabber,
            say=lambda text: self.bridge.entry.emit("info", "", "", text), perf=self.perf,
            on_done=lambda results, cancelled: self.bridge.experiment_done.emit(results, cancelled),
            app_dir=APP_DIR, low_default=low, step_s=step_s, countdown_s=countdown,
            corner=str(self.cfg.get("deney.kose") or "sag_ust"), folder=APP_DIR / "tani",
            foreground=self._front_program, window_state=lambda: self.overlay.probe_state,
            front_window=winutil.foreground_window,
            # (ekran iş parçacığı da bu öncelikte çalışır: ScreenWorker.run)
            thread_setup=lambda: winutil.set_thread_priority(winutil.THREAD_PRIORITY_BELOW_NORMAL))
        self._experiment = exp
        self._experiments += 1
        self._experiment_started_t = time.monotonic()
        self.settings.set_experiment_running(True)
        if self.fps_guide is not None:
            self.fps_guide.set_running(True)
        self.mini.add_line(
            "info", "DENEY", "",
            f"FPS deneyi (2) başlıyor: {len(steps)} adım, yaklaşık {round(exp.duration())} saniye. Şimdi oyuna dönün "
            "(oyun önde kalsın) ve oyunun FPS sayacını telefonla çekin; ekranda \"FPS deneyi bitti\" yazınca bırakın. "
            "Deney sürerken canlı çeviri kapalıdır ve ekran birkaç adımda boş görünür (bilerek)."
            + ("" if wgc else " (WGC adımları atlanıyor: paketleri kurulu değil; kur.bat kurar.)"))
        exp.start()

    def _on_experiment_done(self, results, cancelled: bool) -> None:
        no_game = bool(getattr(self._experiment, "no_game", False))
        self._experiment = None
        self.settings.set_experiment_running(False)
        if self.fps_guide is not None:
            self.fps_guide.set_running(False)
        if cancelled and no_game:
            return                    # oyun öne gelmedi: nedeni deneyin kendisi yan pencereye yazdı
        if cancelled:
            self.mini.add_line("info", "DENEY", "", f"FPS deneyi yarıda kaldı ({len(results or [])} adım ölçüldü).")
            return
        self.mini.add_line(
            "info", "DENEY", "",
            f"FPS deneyi bitti ({len(results or [])} adım). Çektiğiniz videoyu, {LOG_PATH.name} dosyasını ve 'tani' "
            "klasörünü gönderin: adımların ölçüleri günlükte, oyun ekranının dört köşesinin (FPS sayacı birindedir) "
            "her adımdaki görüntüsü 'tani' klasöründe (deney_….png).")
        counted = deney.count_summary(results)
        if counted:
            self.mini.add_line("info", "DENEY", "", counted)

    def _stop_experiment(self) -> None:
        """Kapanışta: süren deney durdurulur ve toparlanması (yardımcı süreçler, yakalama oturumları) beklenir."""
        exp = self._experiment
        if exp is None:
            return
        exp.cancel.set()
        exp.join(timeout=3.0)

    def _reset_perf(self) -> None:
        self.perf.reset()
        self.translator.clear_samples()
        self.settings.set_perf_summary(self.perf.summary())
        self.mini.add_line("info", "RAPOR", "", "Performans ölçümü sıfırlandı: yeni deneme başladı.")

    # --- durum ve çıktıların yönlendirilmesi (arayüz iş parçacığı) ----------------------------
    def _on_translation_event(self, text: str, level: str) -> None:
        """Çeviri motorundan bir kez söylenecek haber: internet kesildi/geldi, çevrim dışı model iniyor/hazır/olmadı."""
        self.mini.add_line("error" if level == "error" else "info", "ÇEVİRİ", "", text)
        if text.startswith("İnternet yok"):
            self.bridge.toast.emit("İnternet yok: çevrim dışı çeviri kullanılıyor")
        elif text.startswith("İnternet geldi"):
            self.bridge.toast.emit("İnternet geldi: çevrim içi çeviri")
        elif text.startswith("Google çeviri isteklerini") and "Microsoft çeviriyor" in text:
            self.bridge.toast.emit("Google istekleri sınırladı: Microsoft çeviriyor")
        elif text.startswith("Google çeviri isteklerini"):
            self.bridge.toast.emit("Google istekleri sınırladı: şimdilik çevrim dışı çeviri")
        elif text.startswith("Google yeniden"):
            self.bridge.toast.emit("Google yeniden yanıt veriyor: çevrim içi çeviri")

    def _on_away(self, name: str) -> None:
        """Canlı çeviri bekliyor (önde başka bir programın penceresi var) ya da yeniden sürüyor (name boş)."""
        self._away = name if self.cfg.get("features.live_screen") else ""
        kind = self._away if self._away in onde.REASONS else "program"
        if self._away and kind not in self._away_told:
            self._away_told.add(kind)
            how = ("bu davranışı Ayarlar > Çeviri > \"Oyun önde değilken canlı çeviriyi beklet\" kutusundan "
                   "kapatabilirsiniz.")
            if kind == onde.WHY_HIDDEN:      # oyun simge durumuna indi, gizlendi ya da kapandı
                text = ("Çevrilen program (oyun) ekranda değil: canlı çeviri bekliyor, masaüstündeki yazılar "
                        f"okunmuyor. Oyuna dönünce kendiliğinden sürer; {how}")
            elif kind == onde.WHY_DESKTOP:   # canlı çeviri açıldı ama ekranda yalnızca masaüstü var
                text = ("Ekranda çevrilecek bir program yok (yalnızca masaüstü görünüyor): canlı çeviri bekliyor. "
                        f"Oyun öne gelince kendiliğinden başlar; {how}")
            else:
                text = (f"Önde başka bir program var ({name}): canlı çeviri bekliyor, o programın yazıları okunmuyor. "
                        "Oyuna dönünce kendiliğinden sürer. Başka bir programı çevirmek için canlı çeviriyi o program "
                        f"öndeyken kapatıp açın; {how}")
            self.mini.add_line("info", "BİLGİ", "", text)
        self._refresh_mini_status()

    def _on_status(self, key: str, text: str, level: str) -> None:
        if key != "general":
            self.settings.set_status(key, text, level)
            self._statuses[key] = (text, level)
        if key == "ceviri":
            self.mini.set_sub_status(text, level)    # durumun altındaki satır: çeviri nereden geliyor
        self._refresh_mini_status()

    def _refresh_mini_status(self) -> None:
        ocr = self._statuses.get("ocr")
        if ocr and ocr[1] == "error":
            self.mini.set_status("Ekran okuma açılamadı — ayrıntı için Ayarlar > Bilgisayar", "error")
        elif self.cfg.get("features.live_screen") and self._away in onde.REASONS:
            self.mini.set_status(f"Canlı çeviri bekliyor · {self._away}", "warn")
        elif self.cfg.get("features.live_screen") and self._away:
            self.mini.set_status(f"Canlı çeviri bekliyor · önde: {self._away}", "warn")
        elif self.cfg.get("features.live_screen"):
            where = "seçili alan" if self.cfg.get("region") else "tüm ekran"
            self.mini.set_status(f"● Canlı çeviri açık · {where} izleniyor", "ok")
        else:
            live_key = pretty_hotkey(self.cfg.get("hotkeys.toggle_live_screen"))
            now_key = pretty_hotkey(self.cfg.get("hotkeys.translate_region"))
            self.mini.set_status(f"Hazır · {live_key}: canlı çeviri · {now_key}: şimdi çevir", "ok")

    def _on_entry(self, kind: str, label: str, original: str, translation: str) -> None:
        self.settings.add_entry(kind, label, original, translation)
        if kind == "screen":
            self.mini.add_line(kind, label, original, translation)
        elif kind in ("error", "info"):
            self.mini.add_line(kind, "HATA" if kind == "error" else "BİLGİ", "", translation or original)

    # --- yalnızca bir alanı izleme ---------------------------------------------------------
    def select_region(self) -> None:
        if self._selector is not None or self._experiment_blocks():
            return
        self._prev_foreground = winutil.foreground_window()
        selector = RegionSelector(self._game_screen())
        selector.selected.connect(lambda x, y, w, h: self._on_region_selected((x, y, w, h)))
        selector.cancelled.connect(self._on_region_cancelled)
        self._selector = selector
        selector.show()

    def _on_region_selected(self, rect) -> None:
        """Alan seçildi: canlı çeviri ve "şimdi çevir" artık yalnızca bu alana bakar."""
        self._selector = None
        winutil.restore_foreground(self._prev_foreground)
        self.cfg.set("region", list(rect))
        self.overlay.flash_region(rect)
        if self.cfg.get("features.live_screen"):
            self.screen_worker.set_live(True, rect, self._watch_screen())
            self.bridge.toast.emit("Canlı çeviri artık yalnızca seçili alanı izliyor")
        else:
            self.screen_worker.request_inplace(rect)
            self.bridge.toast.emit("Alan seçildi · bundan sonra yalnızca burası okunur")
        self._refresh_mini_status()

    def _on_region_cancelled(self) -> None:
        self._selector = None
        winutil.restore_foreground(self._prev_foreground)

    def _watch_screen(self) -> tuple:
        """Oyun ekranının tamamı (fiziksel piksel): önde başka bir programın penceresi var mı diye bakılırken
        kullanılır (seçili alan küçük olsa da pencere bütün ekrana göre değerlendirilir)."""
        return screen_physical_rect(self._game_screen())

    def _scan_rect(self) -> tuple:
        """Canlı çevirinin ve şeritli okumanın alanı: seçili alan varsa o, yoksa oyun ekranı."""
        region = self.cfg.get("region")
        if region:
            return tuple(int(v) for v in region)
        return screen_physical_rect(self._game_screen())

    def clear_region(self) -> None:
        self.cfg.set("region", None)
        if self.cfg.get("features.live_screen"):
            self.screen_worker.set_live(True, self._scan_rect(), self._watch_screen())
        self.bridge.toast.emit("Alan kaldırıldı · tüm ekran okunacak")
        self._refresh_mini_status()

    # --- okunmayacak yerler (Discord'un ad listesi gibi) -------------------------------------
    IGNORE_MAX_SHARE = 0.5      # ekranın bundan büyük kısmı "okunmasın" diye seçilemez: yanlışlıkla olmuştur

    def select_ignored(self) -> None:
        if self._selector is not None or self._experiment_blocks():
            return
        self._prev_foreground = winutil.foreground_window()
        selector = RegionSelector(self._game_screen(), "Okunmayacak yeri fareyle seçin")
        selector.selected.connect(lambda x, y, w, h: self._on_ignored_selected((x, y, w, h)))
        selector.cancelled.connect(self._on_region_cancelled)
        self._selector = selector
        selector.show()

    def _on_ignored_selected(self, rect) -> None:
        self._selector = None
        winutil.restore_foreground(self._prev_foreground)
        _x, _y, w, h = self._watch_screen()
        if rect[2] * rect[3] > self.IGNORE_MAX_SHARE * w * h:
            self.bridge.toast.emit("Seçilen yer çok büyük · yalnızca okunmayacak yazının çevresini seçin")
            return
        self.overlay.flash_region(rect)
        self._set_ignored([list(r) for r in ignored_regions(self.cfg)] + [list(rect)])
        self.bridge.toast.emit("Burası artık okunmayacak")

    def clear_ignored(self) -> None:
        self._set_ignored([])
        self.bridge.toast.emit("Okunmayacak yerler kaldırıldı · her yer okunuyor")

    def _set_ignored(self, rects: list) -> None:
        self.cfg.set("ignore_regions", rects)
        self.settings.set_ignored_count(len(rects))
        if self.cfg.get("features.live_screen"):       # baştan okunsun: oradaki şerit hemen kalksın / gelsin
            self.screen_worker.set_live(True, self._scan_rect(), self._watch_screen())

    def _tell_discord(self) -> None:
        """Canlı çeviri açılırken Discord açıksa, ad listesinin çevrilmemesi için ne yapılacağı bir kez söylenir."""
        if self.cfg.get("ui.overlay_told") or ignored_regions(self.cfg) or not winutil.discord_open():
            return
        self.cfg.set("ui.overlay_told", True)
        self.mini.add_line("info", "BİLGİ", "", "Discord açık. Oyunun üstünde kanaldaki kişilerin adlarını gösteriyorsa "
                           "program onları da çevirir: Discord'un kullanıcı ayarlarından oyun içi katmanı (Overlay) kapatın. "
                           "Kapatmak istemezseniz Ayarlar > Çeviri > \"Okunmayacak yer seç…\" ile listenin yerini "
                           "seçin.")

    # --- ekran çevirisi: aynı tuşa ikinci kez basınca oyun ekranındaki çeviri kalkar ---------------
    def _oneshot_strips_shown(self) -> bool:
        ov = self.overlay
        return bool(ov.enabled and ov.strips and not ov.strips_live)

    def clear_screen_translation(self, toast: bool = True) -> None:
        """Oyun ekranındaki çeviri şeritlerini kaldırır; canlı ekran çevirisini kapatır."""
        if self.cfg.get("features.live_screen"):
            self.set_feature("features.live_screen", False)
        self.overlay.clear_strips()
        if toast:
            self.bridge.toast.emit("Ekran çevirisi kaldırıldı")

    def translate_region_once(self) -> None:
        """Ekrandaki (seçiliyse yalnızca alandaki) yazıları bir kez okuyup çevirir; çevirileri ekrandaysa kaldırır."""
        if self._experiment_blocks():
            return
        if self._oneshot_strips_shown():
            self.clear_screen_translation()
            return
        self.bridge.toast.emit("Ekran okunuyor…")
        self.screen_worker.request_inplace(self._scan_rect())

    def _on_screen_blocks(self, rect, blocks, live: bool, fresh=None) -> None:
        """Yerinde çeviri sonucu (ekran iş parçacığında): şeritler oyun ekranına, yeni yazılar yan pencereye."""
        if live and not self.cfg.get("features.live_screen"):
            return   # canlı çeviri kapatıldıktan sonra gelen okuma
        if not live and not blocks:
            if getattr(self.screen_worker, "last_capture_black", False):
                msg = ("Ekran görüntüsü simsiyah geldi: oyun özel (exclusive) tam ekranda olabilir. Oyunun görüntü "
                       "modunu 'Pencereli tam ekran' yapın ve oyunun Windows'ta ana ekranda açık olduğundan emin olun.")
                self.bridge.entry.emit("error", "", "", msg)
            else:
                self.bridge.entry.emit("info", "", "", "Çevrilecek İngilizce yazı bulunamadı.")
            self.bridge.toast.emit("Yazı bulunamadı")
            return
        self.bridge.screen_blocks.emit(rect, list(blocks), bool(live))
        items = list(fresh or []) if live else list(blocks)
        if not items:
            return
        self.bridge.entry.emit("screen", "EKRAN", "\n".join(b["text"] for b in items),
                               "\n".join(b["translation"] for b in items))

    # --- kısayollar ve ayarlar -------------------------------------------------------------
    def on_hotkey(self, name: str, down: bool) -> None:
        if name not in ACTIONS or not down or self._experiment_blocks():
            return
        if name == "select_region":
            self.select_region()
        elif name == "translate_region":
            self.translate_region_once()
        elif name == "toggle_live_screen":
            self.set_feature("features.live_screen", not self.cfg.get("features.live_screen"))

    def record_hotkey(self, action: str) -> None:
        title = ACTIONS.get(action, action)
        current = self.cfg.get(f"hotkeys.{action}") or ""

        def validator(spec: str):
            return check_hotkey(spec, self._bindings(), action)

        self.hotkeys.paused = True
        try:
            dialog = HotkeyDialog(self.settings, title, current, validator)
            accepted = bool(dialog.exec())
            spec = dialog.spec
        finally:
            self.hotkeys.paused = False
        if accepted and spec:
            self._apply_hotkey(action, spec)

    def clear_hotkey(self, action: str) -> None:
        self._apply_hotkey(action, "")

    def _dedupe_hotkeys(self) -> None:
        """Aynı kombinasyon iki işe atanmışsa sonrakini boşaltır (canlı çeviri sonradan eklendi: sırası en son)."""
        order = [a for a in ACTIONS if a != "toggle_live_screen"] + ["toggle_live_screen"]
        used: set[str] = set()
        for action in order:
            spec = normalize(self.cfg.get(f"hotkeys.{action}"))
            if not spec:
                continue
            if spec in used:
                log.warning("Kısayol çakışması: %s=%s boşaltıldı", action, spec)
                self.cfg.set(f"hotkeys.{action}", "")
            else:
                used.add(spec)

    def _bindings(self) -> dict:
        """Yalnızca bilinen işlemlerin kısayolları (eski sürümlerden kalan anahtarlar yok sayılır)."""
        return {k: v for k, v in (self.cfg.get("hotkeys") or {}).items() if k in ACTIONS}

    def _apply_hotkey(self, action: str, spec: str) -> None:
        self.cfg.set(f"hotkeys.{action}", spec)
        self.hotkeys.set_bindings(self._bindings())
        self.settings.update_hotkeys()
        self.mini.set_hotkeys(self._bindings())
        if action == "toggle_live_screen":
            self._refresh_mini_status()   # durum satırı kısayolu gösteriyor
        self.bridge.toast.emit(f"{ACTIONS.get(action, action)}: {pretty_hotkey(spec)}")

    def _on_strip_edge(self, edge: str) -> None:
        self.cfg.set("ui.hotkey_strip", edge)
        self.mini.set_strip_edge(edge)

    def rediagnose(self) -> None:
        """Ayarlar > 'Yeniden tanıla': bilgisayarı yeniden tanır ve en iyi ayarları hemen uygular."""
        self.diagnosis = tanilama.diagnose(len(QGuiApplication.screens()))
        changed, notes, _ = tanilama.apply(self.cfg, self.diagnosis, force=True)
        self._auto_notes = notes
        for path, value in changed.items():
            if path in self.settings.checks:
                self.set_feature(path, value)
        self.settings.set_diagnosis(tanilama.report_lines(self.diagnosis), notes)
        if changed:
            msg = "Bu bilgisayar için en iyi ayarlar uygulandı."
        else:
            msg = "Ayarlar zaten bu bilgisayar için en iyi durumda."
        self.bridge.entry.emit("info", "", "", msg)

    def set_feature(self, path: str, value: bool) -> None:
        self.settings.set_checked(path, value)
        self.on_feature(path, value)

    def on_feature(self, path: str, value: bool) -> None:
        value = bool(value)
        self.cfg.set(path, value)
        if path == "features.live_screen":
            if value and self._experiment_blocks():      # FPS deneyi sürerken açılmaz
                self.cfg.set("features.live_screen", False)
                self.settings.set_checked("features.live_screen", False)
                self.mini.set_live(False)
                return
            self.mini.set_live(value)
            if value:
                self._live_starts += 1
                self._tell_discord()
            rect = self._scan_rect()
            self._away = ""
            self.screen_worker.set_live(value, rect, self._watch_screen())
            self.overlay.set_live(value)
            where = "seçili alan" if self.cfg.get("region") else "tüm ekran"
            self.bridge.toast.emit(f"Canlı çeviri: AÇIK ({where})" if value else "Canlı çeviri: KAPALI")
            self._refresh_mini_status()
        elif path in ("screen.strip_over", "screen.previous_line"):
            self.overlay.relayout_strips()
        elif path == "screen.wgc":
            self.screen_worker.set_capture_wgc(value)
            self.mini.add_line("info", "BİLGİ", "", "Yeni ekran yakalama (WGC): "
                               + ("AÇIK. Canlı çeviri açıkken 1-3 saniyede devreye girer; olmazsa program eski "
                                  "yöntemle sürer (günlüğe yazar)." if value
                                  else "KAPALI. Yakalama eski yöntemle (DXGI) çalışır."))
        elif path == "screen.dxgi_hold":
            self.screen_worker.set_capture_hold(value)
            self.mini.add_line("info", "BİLGİ", "", "Ekran yakalamada kareyi elde tutma (deneysel): "
                               + ("AÇIK. Çeviriler gecikir ya da gelmezse kapatın." if value else "KAPALI."))
        elif path == "features.overlay":
            self.overlay.set_enabled(value)
        elif path == "ui.mini_on_top":
            self.mini.set_on_top(value)

    def _on_ocr_lang(self, tag: str) -> None:
        self.cfg.set("ocr_language", tag)
        self.screen_worker.set_language(tag)

    def _on_game_screen(self, index: int) -> None:
        self.cfg.set("screen_index", int(index))
        screens = QGuiApplication.screens()
        if 0 <= index < len(screens):
            self.overlay.set_screen(screens[index])
            if self.cfg.get("features.live_screen"):
                self.screen_worker.set_live(True, self._scan_rect(), self._watch_screen())
            self.bridge.toast.emit("Çeviriler bu ekranda gösterilecek")

    def _on_font_size(self, pt: int) -> None:
        self.cfg.set("ui.mini_font_pt", int(pt))
        self.mini.set_font_size(int(pt))

    def _copy_to_clipboard(self, text: str) -> None:
        try:
            QGuiApplication.clipboard().setText(text)
        except Exception:
            log.exception("Panoya kopyalanamadı")

    def _copy_requested(self, text: str) -> None:
        self._copy_to_clipboard(text)
        self.bridge.toast.emit("Panoya kopyalandı")

    # --- kapanış --------------------------------------------------------------------------
    WORKER_WAIT_S = 3.0     # kapanırken ekran işçisinin bitmesi en çok bu kadar beklenir

    def _wait_screen_worker(self) -> None:
        """Kapanırken ekran işçisinin bitmesi kısa süre beklenir: yakalama yardımcı sürecini o kapatır ve
        sayılarını günlüğe o yazar ("Ekran yakalama: WGC kapandı (…)"). Beklenmeden çıkılınca o satır yazılamıyor
        (kayıtlarda yoktu), yardımcı süreç de bağlantısı kopunca kendi kendine kapanıyordu."""
        worker = self.screen_worker
        alive, join = getattr(worker, "is_alive", None), getattr(worker, "join", None)
        if not callable(alive) or not callable(join) or not alive():
            return
        join(self.WORKER_WAIT_S)
        if alive():
            log.warning("Ekran işçisi %.0f sn içinde bitmedi; beklenmeden kapanılıyor", self.WORKER_WAIT_S)

    def shutdown(self) -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        log.info("Kapanıyor")
        try:   # konum çerçeveyle (move ile aynı), boyut iç alan (resize ile aynı): açılışta kaymasın
            p, g = self.mini.pos(), self.mini.geometry()
            self.cfg.set("ui.mini_geometry", [p.x(), p.y(), g.width(), g.height()], save=False)
        except Exception:
            pass
        steps = [self._stop_experiment, self.hotkeys.stop, self.screen_worker.stop, self._wait_screen_worker,
                 self.perf.stop, self.cfg.save]
        done = getattr(self.translator, "close", None) or getattr(self.translator, "flush", None)
        if callable(done):
            steps.append(done)             # yeni çeviriler diskteki önbelleğe; bekleyen istekler bırakılır
        for action in steps:
            try:
                action()
            except Exception:
                log.exception("Kapanış adımı hata verdi")
        for window in (self.overlay, self.settings, self.glossary, self.fps_guide):
            try:
                window.hide()
            except Exception:
                pass
        QTimer.singleShot(0, self.qapp.quit)


def _setup_logging() -> None:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    handlers: list[logging.Handler] = []
    try:
        handlers.append(logging.handlers.RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=2,
                                                             encoding="utf-8"))
    except Exception:
        pass
    handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(threadName)s %(name)s: %(message)s")

    def _hook(exc_type, exc, tb):
        logging.getLogger("oyun_cevirmeni").critical("Yakalanmamış hata", exc_info=(exc_type, exc, tb))

    sys.excepthook = _hook

    def _thread_hook(args):
        logging.getLogger("oyun_cevirmeni").error(
            "İş parçacığı hatası (%s)", args.thread.name if args.thread else "?",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    threading.excepthook = _thread_hook


# Tek kopya kilitleri: programın iki kopyası ya da çok eski bir sürümüyle birlikte açılması engellenir
# (kısayollar çakışır).
OLD_MUTEX = "OyunCevirmeni_TekKopya"
MUTEX = "OyunCevirmeni5_Ceviri_TekKopya"
AUTO_CHECK_AFTER_MS = 20_000     # yeni sürüm açılıştan bu kadar sonra denetlenir (açılışı yavaşlatmasın)


def main() -> None:
    _setup_logging()
    title = edition.NAME
    if not winutil.single_instance(MUTEX):
        # kilit eski adlı sürümle ortaktır: açık olan o da olabilir (kısayolları çakışırdı)
        winutil.message_box(f"{title} (ya da eski adıyla {edition.OLD_NAME}) zaten açık: görev çubuğuna bakın. Eski "
                            "sürüm açıksa önce onu kapatın.", title)
        return
    if winutil.mutex_exists(OLD_MUTEX):
        winutil.message_box("Eski sürüm (Oyun Çevirmeni 4.x) açık. Önce onu kapatın: kısayolları bu programla "
                            "çakışır.", title)
        return
    winutil.set_app_id("Versanda.Ceviri")      # görev çubuğunda Python'un değil programın simgesi görünsün
    qapp = QApplication(sys.argv)
    qapp.setApplicationName(edition.NAME)
    try:
        icon = os.path.join(os.path.dirname(os.path.abspath(__file__)), "veri", edition.ICON_FILE)
        if os.path.isfile(icon):
            qapp.setWindowIcon(QIcon(icon))
    except Exception:  # noqa: BLE001 — simge bir süs: yüklenemezse program yine açılır
        log.debug("Program simgesi yüklenemedi", exc_info=True)
    qapp.setQuitOnLastWindowClosed(False)
    apply_dark_theme(qapp)
    app = App(qapp)
    app.start()
    code = qapp.exec()
    log.info("Çıkış kodu %s", code)
    sys.exit(code)
