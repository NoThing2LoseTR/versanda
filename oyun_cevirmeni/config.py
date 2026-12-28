"""Ayarlar: varsayılanlar + ayarlar.json dosyası."""
from __future__ import annotations

import copy
import json
import logging
import shutil
import threading
import time
from pathlib import Path

from . import edition

APP_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = APP_DIR / "ayarlar.json"
LOG_PATH = APP_DIR / edition.LOG_NAME

log = logging.getLogger(__name__)

DEFAULTS: dict = {
    # Ekran yazısının çevrileceği dil
    "incoming_target": "tr",
    # Ekrandaki yazının dili (Windows OCR dil etiketi)
    "ocr_language": "en-US",
    # Oyunun açık olduğu ekran (-1 = ana ekran)
    "screen_index": -1,
    "features": {
        "live_screen": False,      # canlı ekran çevirisi (her açılışta kapalı başlar)
        "overlay": True,           # oyun ekranındaki katman (ana anahtar)
    },
    # Sol elle iki tuşluk kombinasyonlar. Alt'lı kombinasyonlar Windows'a kaydedilir ve oyuna iletilmez.
    "hotkeys": {
        "toggle_live_screen": "ALT+V",   # canlı ekran çevirisi aç/kapa
        "translate_region": "ALT+C",     # ekrandaki (seçiliyse yalnızca alandaki) yazıları bir kez çevir
        "select_region": "ALT+F5",
    },
    # Seçili ekran alanı [x, y, genişlik, yükseklik] (fiziksel piksel)
    "region": None,
    # Okunmayacak yerler [[x, y, genişlik, yükseklik], …] (fiziksel piksel): başka programların oyunun üstüne çizdiği
    # yazılar, örneğin Discord'un ad listesi (Ayarlar > Çeviri > "Okunmayacak yer")
    "ignore_regions": [],
    "translator": {
        "mode": "online",       # online: çevrim içi (aşağıdaki motor) | offline: çevrim dışı (bilgisayardaki model)
                                # | fast: hızlı (canlı ekran çevirisinde önce model, ardından çevrim içi düzeltir)
        "engine": "google",     # çevrim içi motor: google | deepl | ollama
        "backup_engine": "microsoft",    # Google istekleri sınırlarsa (HTTP 429) ya da yanıt vermezse çeviren yedek
                                         # çevrim içi hizmet: microsoft | "" (yok: doğrudan çevrim dışı modele düşer)
        "backup_after_s": 0.25,          # Google bu kadar saniyede yanıt vermezse aynı yazı yedek hizmete de
                                         # sorulur, hangisi önce gelirse o gösterilir (Google o sırada genel olarak
                                         # yavaşsa beklenmeden ikisine birden sorulur); 0: yalnızca Google sınır
                                         # koyunca ya da hiç yanıt vermeyince yedek hizmet
        "offline_fallback": True,        # çevrim içi motor yanıt vermezse (internet yok) çevrim dışı modele düş
        "offline_auto_download": True,   # çevrim dışı model yoksa açılışta arka planda indir (~650 MB, bir kez)
        "online_timeout_s": 2.5,         # çevrim dışı model hazırken Google en çok bu kadar beklenir
        "glossary": True,                # düğme/menü yazıları ("Buy", "Confirm") yerleşik sözlükten çevrilir
        "game_glossary": True,           # oyun sözlüğü: adlar çevrilmez, terimler sabit (bkz. oyun_sozlugu.py)
        "auto_names": True,              # oyunun uydurma adlarını program kendisi bulur (bkz. ad_bul.py)
        "offline_use_online_cache": True,  # çevrim dışı kipte, daha önce internetten çevrilmiş yazı
                                           # bellekten gelir (model yalnızca yeni yazıyı çevirir)
        "local_device": "auto",          # çevrim dışı model: auto ve cpu (işlemci) | cuda (ekran kartı; oyun
                                         # ekran kartını doldurduğu için çok yavaşlar, önerilmez)
        "local_compute_type": "auto",    # auto | float16 | int8_float16 (ekran kartında)
        "local_threads": 0,              # işlemcide kullanılacak çekirdek (0: kendiliğinden, çekirdeklerin dörtte biri)
        "local_beam": 0,                 # arama genişliği (0: kendiliğinden; 1: en hızlı, 4: biraz daha iyi ama yavaş)
        "local_repo": "",                # başka bir NLLB CTranslate2 deposu (boş: yerleşik liste)
        "local_model_dir": "",           # elle indirilmiş model klasörü (boş: modeller klasörü)
        "deepl_api_key": "",
        "ollama_model": "qwen2.5:7b",
        "ollama_url": "http://127.0.0.1:11434",
        "disk_cache": True,     # çeviriler ceviri_onbellek.json'da saklanır: aynı yazı sonraki açılışta anında gelir
        "hedge_after_s": 0.6,   # Google yanıtı EN ERKEN bu kadar gecikirse aynı istek bir daha gönderilir; Google
                                # o sırada genel olarak yavaşsa daha geç (bkz. Translator._hedge_delay; 0: kapalı)
        "split_sentences": False,  # true: uzun, birkaç cümlelik yazı Google'a cümle cümle, aynı anda istenir.
                                   # Ölçümde kazandırmadı (bkz. Translator._google_sentences)
    },
    "ui": {
        "screen_text_seconds": 20,   # bir kez çevrilen yazıların şeritleri kaç saniye kalır
        "font_scale": 1.0,
        "strip_font_add_pt": 2,      # çeviri şeritlerinin yazısı bu kadar punto büyük
        "previous_line_seconds": 3.0,  # önceki diyalog satırının çevirisi yenisinin üstünde kaç saniye kalır
        "overlay_opacity": 0.75,
        "mini_font_pt": 15,        # yan ekrandaki 3 satırlık pencerenin yazı boyutu
        "mini_on_top": False,           # varsayılan kapalı: pencere başka pencerelerin üstünde kalmaz
        "hotkey_strip": "bottom",  # kısayol şeridinin yan penceredeki yeri: bottom | top | left | right | off
        "mini_geometry": None,     # [x, y, genişlik, yükseklik]
        "first_run_done": False,
        "overlay_told": False,     # Discord açıkken ad listesinin nasıl kapatılacağı bir kez söylendi
        "shortcuts_made": False,   # açılışta eksik kısayol (klasör, Başlat menüsü) bir kez kondu (kisayol.py)
        "layout_tried": "",        # eski düzenin dosyalarını kaldırma hangi sürümde denendi (kisayol.py)
    },
    "screen": {
        "upscale_small": True,
        # auto: canlı çeviride Windows 11'de WGC (aşağıdaki "wgc" açıksa), olmazsa DXGI, o da olmazsa GDI
        # wgc : WGC'yi Windows 10'da da dener (ekranın çevresine sarı çerçeve çizilir) | dxgi | gdi
        "capture_backend": "auto",
        "wgc": True,               # canlı çeviride ekran WGC ile yakalanır (FPS sayacı düşmez; bkz. yakala_wgc.py)
        "wgc_full_speed": True,    # WGC yardımcı süreci normal öncelikte ve arka plan kısıtlaması olmadan çalışır
        "dxgi_hold": False,        # DXGI karesini bir sonraki bakışa kadar elde tut (bkz. ScreenGrabber._hold_frame).
                                   # FPS deneyinde işe yaramadı (pencereyle birlikte 56, onsuz 55 kare/sn);
                                   # kutusu kaldırıldı, ayar yalnızca dosyadan açılabilir
        "pause_when_away": True,   # önde başka bir programın penceresi varken canlı çeviri bekler (bkz. onde.py)
        "word_check": True,        # aynı yazının iki okunuşundan sözlüğe göre düzgün olanı geçerli (bkz. sozcukler.py)
        "live_interval_s": 0.2,    # canlı çeviride ekrana bakma aralığı (yazı hareketliyken 0,1 sn'ye iner)
        "live_fast_interval_s": 0.1,
        "dual_pass": "auto",       # ikinci okuma (renkli zemindeki beyaz yazı): "auto" yalnızca ilk okuma bozuksa
        "strip_over": True,        # çeviri şeridi İngilizce yazının tam üstüne (False: üstüne/yanına)
        "previous_line": True,     # yeni diyalog gelince öncekinin çevirisi üstünde soluk kalır (ui.previous_line_seconds)
        "color_text": True,        # koyu zemindeki renkli sözcükler (kırmızı, mor) de gri/beyaz yazı gibi okunur
        "fill_gaps": True,         # okunamayan kalın sayının ("15%") boşluğu ayrıca okunup satıra eklenir
        "settle_max_s": 0.2,       # beliren yazı durulunca okunur; en çok bu kadar beklenir (0: hiç beklenmez)
        "settle_calm_max_s": 0.6,  # durgun yerde açılan kutu belirmeyi/kaymayı bitirene kadar en çok bu kadar
        "live_wait_interval_s": 0.05,  # durulma beklenirken bakma aralığı
        "live_slow_interval_s": 0.2,   # ekran görüntüsü almak yavaşken (ekran kartı meşgul) en çok bu kadar ara
                                       # verilir (bkz. ScreenWorker._slow_grab_interval)
        "hold_strips": True,       # çevrilmiş duran yazı, arkası kıpırdadıkça yeniden okunmaz (False: her kıpırtıda yeniden okunur)
        "line_reader": True,       # cümle satırları modelle bir daha okunur (kalın sayılar, altyazıda düşen harfler)
        "line_finder": True,       # şüpheli satırların yeri modelle bulunur (parçalı/eksik okunan altyazı; satir_bul.py)
        "reader_threads": 0,       # modelin kullanacağı işlemci çekirdeği (0: kendiliğinden, 2-4)
        "debug_dump": False,       # tanı kaydı: okunan ekran parçaları ve OCR'ın okuduğu satırlar 'tani' klasörüne
        "async_translate": True,   # canlı çeviride çeviri arka planda beklenir, ekran izlenmeye devam eder
        "ocr_max_pixels": 2073600,  # tüm ekran en çok bu kadar piksele (1920x1080) küçültülerek okunur
        "inplace_languages": [],   # şerit çekilecek diller; boşsa ekran yazısının dili + İngilizce
    },
    # Oyun takılmasın: program düşük öncelikte çalışır (kısayollar yine anında algılanır)
    "perf": {
        "low_priority": True,
        "low_gpu_priority": True,   # ekran kartı önceliği de "normalin altı" (low_priority açıkken; bkz. App.start)
        "monitor": True,            # performans raporu için 2 saniyede bir ölçüm (performans_raporu.txt)
    },
    # FPS deneyi (deney.py; Ayarlar > Bilgisayar > "FPS deneyi")
    "deney": {
        "adim_s": 7,                # bir adımın süresi
        "geri_sayim_s": 10,         # düğmeye basıldıktan sonra oyuna dönmek için
        "kose": "sag_ust",          # oyunun FPS sayacının durduğu köşe: sag_ust | sol_ust | sag_alt | sol_alt
    },
    # Açılıştaki otomatik tanılama (tanilama.py): ekran sayısı ve ekran kartı değişince en iyi ayarları seçer
    "tanilama": {
        "otomatik": True,
        "imza": "",                 # son uygulandığı donanım (değişince yeniden uygulanır)
    },
    # Güncelleme (Ayarlar > Bilgisayar > Güncelleme)
    "guncelleme": {
        "ayarlari_koru": True,      # kapalıysa SONRAKİ sürüm başlangıç ayarlarıyla açılır, bir kez (bkz. fresh_start)
        "otomatik": True,           # yeni sürüm her açılışta kendiliğinden denetlenir (bkz. guncelle_ag.py; indirmez)
    },
}

MIGRATION_LEVEL = 17
BACKUP_DIR = "yedek"
BACKUP_FILES = ("ayarlar.json", "ceviri_onbellek.json", "oyun_sozlugu.txt")
ALPHA_NOTE = ("Ayarlar yeniden düzenlendi (beş sekme, bütün yazılar aynı boyda), bu "
              "pencereye \"Canlı çeviri\" düğmesi geldi. Yeni: oyun sözlüğü (adlar çevrilmez; Ayarlar > Çeviri) ve "
              "\"Deneme paketi hazırla\" (Ayarlar > Bilgisayar: günlük, rapor ve tanı kayıtları tek dosyada). "
              "Ayarlarınız ve çeviri belleğiniz 'yedek' klasörüne kopyalandı.")


def backup_user_files(cfg, version: str) -> Path | None:
    """Programın sürümü değiştiyse kullanıcının dosyalarını (ayarlar, çeviri belleği, oyun sözlüğü) program
    klasöründeki 'yedek' klasörüne kopyalar; kopyalandıysa klasörü döndürür.

    Yeni sürümün ayarları güncellemesinden ÖNCE çağrılır: yedek, eski sürümün yazdığı hâlidir. Eski sürüme dönmek
    isteyen yalnızca eski zip'i aynı yere çıkarır (ayar dosyası iki yönde de okunur); bir şey ters giderse dosyalar
    yedekten geri kopyalanır. Kopyalama olmazsa program yine açılır (yedek yardımcıdır)."""
    last = str(cfg.get("program_surumu") or "")
    if last == version:
        return None
    folder = None
    try:
        name = (last or "onceki-surum") + time.strftime("_%Y-%m-%d_%H-%M-%S")
        target = cfg.path.parent / BACKUP_DIR / "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in name)
        for item in BACKUP_FILES:
            source = cfg.path.with_name(item)
            if source.is_file():
                target.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target / item)
                folder = target
    except OSError as exc:
        log.warning("Yedek alınamadı: %s", exc)
    cfg.set("program_surumu", version, save=cfg.path.exists())
    if folder is not None:
        log.info("Sürüm değişti (%s → %s): ayarlar ve çeviri belleği yedeklendi: %s", last or "önceki", version, folder)
    return folder


def ignored_regions(cfg) -> list[tuple[int, int, int, int]]:
    """Kullanıcının seçtiği okunmayacak yerler [(x, y, genişlik, yükseklik)]; ayar dosyası elle bozulmuşsa anlaşılmayan
    girdiler atlanır."""
    value = cfg.get("ignore_regions")
    out = []
    for r in value if isinstance(value, list) else []:
        try:
            x, y, w, h = (int(v) for v in r)
        except (TypeError, ValueError, OverflowError):
            continue
        if w > 0 and h > 0:
            out.append((x, y, w, h))
    return out


KEEP_SETTINGS = "guncelleme.ayarlari_koru"
FRESH_KEEPS = ("program_surumu", "surum", "ui.shortcuts_made", "ui.layout_tried")      # başlangıç ayarlarına dönerken kalanlar
FRESH_NOTE = ("Güncellemeyle birlikte ayarlar başlangıç değerlerine döndü (\"Güncellerken ayarlarımı koru\" kapalıydı). "
              "Eski ayarlarınız '{}' klasöründe; sözlüğünüz ve çeviri belleğiniz yerinde.")


def fresh_start(cfg, backup_folder) -> bool:
    """"Güncellerken ayarlarımı koru" kapatılmışsa ve program yeni bir sürümle ilk kez açılıyorsa ayarları
    başlangıç değerlerine döndürür. True: döndürüldü.

    Kurulum hiçbir şey sormaz, üstüne yazar; ayarları korumak ya da sıfırlamak kullanıcının seçeneğidir.
    Seçenek Ayarlar > Bilgisayar > Güncelleme'dedir ve AÇIK gelir:
    güncelleme (programın içinden ya da kur.bat ile) ayarlara dokunmaz. Kapatılırsa bir sonraki sürüm tertemiz
    ayarlarla açılır: bilgisayar yeniden tanınır (bkz. tanilama.apply), Ayarlar penceresi ilk kurulumdaki gibi açılır.

    Yalnızca eski ayar dosyası yedeklendiyse yapılır (backup_folder: backup_user_files'ın döndürdüğü klasör; sürüm
    değişmediyse ya da yedek alınamadıysa None): yedeği olmayan ayar silinmez. Seçenek de başlangıç değerine (açık)
    döner: iş BİR KEZ yapılır. Oyun sözlüğüne, çeviri belleğine, bulunan adlara dokunulmaz."""
    if backup_folder is None or cfg.get(KEEP_SETTINGS, True) is not False:
        return False
    if not (Path(backup_folder) / cfg.path.name).is_file():
        return False
    kept = {key: cfg.get(key) for key in FRESH_KEEPS}
    with cfg._lock:
        cfg.data = copy.deepcopy(cfg.defaults)
    for key, value in kept.items():
        if value is not None:
            cfg.set(key, value, save=False)
    cfg.set("goc", MIGRATION_LEVEL, save=False)      # başlangıç değerleri günceldir: eski sürüm notları çıkmasın
    cfg.save()
    log.info("Ayarlar başlangıç değerlerine döndürüldü (\"ayarlarımı koru\" kapalıydı); eskisi: %s", backup_folder)
    return True


ON_TOP_NOTE = ("\"3 satırlık pencere hep üstte kalsın\" ayarı artık kapalı gelir; bu sürüme geçerken "
               "kapatıldı. Pencerenin başka pencerelerin üstünde durmasını isterseniz Ayarlar'dan yeniden açın.")


DUMP_NOTE = ("\"Tanı kaydı tut\" açık kalmıştı; bu sürüme geçerken kapatıldı. Bir sorunu bildirirken gerekirse "
             "Ayarlar > Bilgisayar'dan yeniden açın. Eski kayıtlar 'tani' klasöründe durur; silebilirsiniz.")


DUMP_ON_NOTE = ("Tanı kaydı açık: ekranda okunanlar 'tani' klasörüne kaydediliyor, diskinizde yer kaplayabilir. "
                "İşiniz bitince Ayarlar > Bilgisayar'dan kapatın.")


def startup_warnings(cfg) -> list[str]:
    """Program her açıldığında ana pencereye yazılan uyarılar. Bir kerelik notlardan (bkz. migrate) ayrıdır:
    uyarının nedeni sürdükçe her açılışta yinelenir, ayarlara bir şey yazılmaz."""
    warnings = []
    if cfg.get("screen.debug_dump"):
        # tanı kaydı yalnız bir sorun bildirilirken açılır; açık unutulmasın
        warnings.append(DUMP_ON_NOTE)
    return warnings


def migrate(cfg) -> list[str]:
    """Eski sürümlerden kalan ayarları bir kez günceller. Yapılanların açıklamasını döndürür.

    Dosya çok eski bir sürümden ya da başka bir programdan kopyalanmış olabilir. Burada bilinmeyen ayarlar dosyada
    durur ama okunmaz."""
    done: list[str] = []
    level = int(cfg.get("goc", 0) or 0)
    there = str(cfg.get("surum") or "")                        # damgasız dosya: çok eski bir sürümün dosyası
    wrote = there.strip().lower()
    ours = wrote in (edition.STAMP, "tek")                     # ("tek": çok eski bir sürümün damgası)
    if there and not ours:
        # Dosyayı başka bir program yazmış: canlı ekran çevirisinin kısayolu orada boş olabilir; varsayılana döner.
        # (Damgasız, çok eski dosyada dokunulmaz: oradaki kısayolu kullanıcı seçmiştir.)
        cfg.set("features.live_screen", DEFAULTS["features"]["live_screen"], save=False)
        cfg.set("hotkeys.toggle_live_screen", DEFAULTS["hotkeys"]["toggle_live_screen"], save=False)
    if level < 2:
        # canlı ekran çevirisi çok daha sık bakar
        if cfg.get("screen.live_interval_s") in (1, 1.0):
            cfg.set("screen.live_interval_s", 0.25, save=False)
    if level < 3:
        # canlı ekran çevirisi saniyede ~10 kez bakar (kısa altyazılar kaçmasın)
        if cfg.get("screen.live_interval_s") in (0.25, 1, 1.0):
            cfg.set("screen.live_interval_s", 0.1, save=False)
    if level < 4:
        # Alt + V canlı ekran çevirisini açıp kapatır; tüm ekranı bir kez çevirmek Alt + C'de.
        # (Çok eski dosyada canlı çevirinin kısayolu yazılı değildir: varsayılanı, yani Alt + V gelir.)
        if cfg.get("hotkeys.translate_screen") == "ALT+V" and (cfg.get("hotkeys.toggle_live_screen") or "ALT+V") == "ALT+V":
            cfg.set("hotkeys.translate_screen", "", save=False)
            cfg.set("hotkeys.toggle_live_screen", "ALT+V", save=False)
            done.append("Alt + V artık canlı ekran çevirisini açıp kapatır (ekran sürekli izlenir). Ekranı bir "
                        "kez çevirmek için Alt + C; ikinci basış çevirileri kaldırır.")
    if level < 5:
        # canlı çeviri oyunu daha az yorar (yazı yokken ekrana daha seyrek bakar, ikinci okuma gerekince)
        if cfg.get("screen.live_interval_s") in (0.1, 0.25, 1, 1.0):
            cfg.set("screen.live_interval_s", 0.2, save=False)
        if cfg.get("screen.dual_pass") is True:
            cfg.set("screen.dual_pass", "auto", save=False)
    if level == 7 and cfg.get("screen.settle_max_s") in (0.35, "0.35"):
        # 0,35 sn'ye inmişti; hızlı yakalama (DXGI) çalışınca açılan seçenek kutusu yarım okunuyordu
        cfg.set("screen.settle_max_s", 0.5, save=False)
    if level < 9 and cfg.get("screen.settle_max_s") in (0.5, "0.5"):
        # beliren yazının durulması en çok 0,2 sn beklenir (0,5 sn'ydi; yazılar geç geliyordu)
        cfg.set("screen.settle_max_s", 0.2, save=False)
    if level < 10:
        # çevrim dışı çeviri ve performans raporu
        done.append("YENİ: çevrim dışı çeviri. Ayarlar'da \"Çeviri\" sekmesinden Çevrim içi (Google) ya da Çevrim "
                    "dışı (bilgisayarda) seçilir. Çevrim içi seçiliyken internet kesilirse program kendiliğinden "
                    "çevrim dışına geçer; bunun için model (~650 MB) arka planda bir kez indirilir. Ayarlardaki "
                    "\"Performans raporu\" iki kipi karşılaştırır.")
    if level < 11:
        # çevrim dışı model işlemcide çalışır (oyun ekran kartını doldurunca bir çeviri 2-3 sn sürüyordu);
        # çekirdek sayıları ve arama genişliği kendiliğinden seçilir (eski varsayılanlar kayıtlıysa bırakılır)
        if cfg.get("translator.local_threads") in (4, "4"):
            cfg.set("translator.local_threads", 0, save=False)
        if cfg.get("translator.local_beam") in (2, "2"):
            cfg.set("translator.local_beam", 0, save=False)
        if cfg.get("screen.reader_threads") in (2, "2"):
            cfg.set("screen.reader_threads", 0, save=False)
        if level >= 10:
            done.append("Ekran yazıları artık kutu/altyazı belirmeyi bitirince ve tamamıyla okunur (yarım "
                        "okunup düzelen şeritler ve geç gelen çeviriler bunun içindi). Çevrim dışı çeviri artık "
                        "ekran kartında değil işlemcide çalışır: oyun ekran kartını doldurduğu için bir çeviri "
                        "2-3 saniye sürüyordu.")
    if level < 12:
        # yavaş kalan Google isteği yazının uzunluğuna göre 0,3-0,6 sn sonra ikinci bağlantıdan yinelenir
        # (her zaman 0,6 sn'ydi; ayarda eski varsayılan kayıtlıysa yenisi yazılır)
        if cfg.get("translator.hedge_after_s") in (0.6, "0.6"):
            cfg.set("translator.hedge_after_s", 0.3, save=False)
    if 1 <= level < 15:
        done.append(ALPHA_NOTE)                 # (ilk kurulumda söylenmez: dönülecek eski sürüm yok)
    if level < 14 and cfg.get("screen.dxgi_hold"):
        # "kareyi elde tut" (deneysel bir kutuydu) FPS deneyinde işe yaramadı; kutu kaldırıldı. Açık
        # kalmışsa kapatılır (artık kapatacak kutu yok).
        cfg.set("screen.dxgi_hold", False, save=False)
    if level < 13:
        # İki çevrim içi önlem geri alındı: erken yinelenen istek asıl istekle AYNI anda dönüyordu (gecikme Google'ın
        # sunucusunda), cümle cümle istemek de süreyi kısaltmıyordu (kazanç yok, istek sayısı artıyordu).
        if cfg.get("translator.hedge_after_s") in (0.3, "0.3"):
            cfg.set("translator.hedge_after_s", 0.6, save=False)
        if cfg.get("translator.split_sentences") is True:
            cfg.set("translator.split_sentences", False, save=False)
    if level < 16 and cfg.get("ui.mini_on_top"):
        # "3 satırlık pencere hep üstte kalsın" ayarı varsayılan olarak kapalı gelir.
        # Önceden iki ekranlı bilgisayarda bu ayarı program kendisi açıyordu (bkz. tanilama.py): kayıtlı
        # "açık" çoğunlukla kullanıcının seçimi değildir. Bir kez kapatılır; sonradan açan için açık kalır.
        cfg.set("ui.mini_on_top", False, save=False)
        if level >= 1:
            done.append(ON_TOP_NOTE)
    if level < 17 and cfg.get("screen.debug_dump"):
        # Tanı kaydı kapalı gelir: ekranda okunan yazıları ve o yerlerin küçük görüntülerini diske yazar, yalnız
        # bir sorun bildirilirken açılır. Bir sorun için açılıp öyle kalmış olabilir: bir kez kapatılır ve
        # söylenir; sonradan açan için açık kalır.
        cfg.set("screen.debug_dump", False, save=False)
        if level >= 1:
            done.append(DUMP_NOTE)
    ocr = str(cfg.get("ocr_language") or "en-US")
    if ocr.split("-")[0].lower() == str(cfg.get("incoming_target") or "tr").split("-")[0].lower():
        # ekran okuma dili çeviri diliyle (Türkçe) aynı olmuştu: oyun yazıları Türkçe okuyucuyla bozuk
        # okunuyordu ("Eşc Back", "FİRE"). Kaydırılan ayarlar sayfasında fare tekerleği açılır listeyi
        # değiştiriyordu (artık değiştirmiyor).
        cfg.set("ocr_language", "en-US", save=False)
        done.append(f"Ekran okuma dili {ocr} olmuştu; oyun yazıları yanlış harflerle okunuyordu (ör. \"Eşc Back\"). "
                    "İngilizce (en-US) yapıldı. Ayarlar sayfasını kaydırırken fare tekerleği açılır listeyi "
                    "değiştirmiş olabilir; artık değiştirmiyor.")
        if level >= MIGRATION_LEVEL:
            cfg.save()
    stamped = there != edition.STAMP
    if stamped:
        cfg.set("surum", edition.STAMP, save=False)     # bu dosyayı en son hangi program yazdı (yukarıya bakın)
    if level < MIGRATION_LEVEL:
        cfg.set("goc", MIGRATION_LEVEL)
    elif stamped and cfg.path.exists():
        cfg.save()
    return done


def deep_merge(base: dict, override: dict | None) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


class Config:
    def __init__(self, path: Path | str = CONFIG_PATH):
        self.path = Path(path)
        self._lock = threading.RLock()
        self.defaults = copy.deepcopy(DEFAULTS)
        self.data: dict = copy.deepcopy(self.defaults)
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                user = json.load(f)
            if isinstance(user, dict):
                self.data = deep_merge(self.defaults, user)
        except Exception as exc:  # bozuk dosya: yedekle, varsayılanlarla devam et
            log.warning("ayarlar.json okunamadı (%s); varsayılanlar kullanılıyor", exc)
            try:
                self.path.replace(self.path.with_suffix(".bozuk.json"))
            except Exception:
                pass

    def save(self) -> None:
        with self._lock:
            try:
                tmp = self.path.with_suffix(".tmp")
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self.data, f, ensure_ascii=False, indent=2)
                tmp.replace(self.path)
            except Exception as exc:
                log.warning("ayarlar kaydedilemedi: %s", exc)

    def get(self, dotted: str, default=None):
        with self._lock:
            cur = self.data
            for part in dotted.split("."):
                if not isinstance(cur, dict) or part not in cur:
                    return default
                cur = cur[part]
            return copy.deepcopy(cur) if isinstance(cur, (dict, list)) else cur

    def set(self, dotted: str, value, save: bool = True) -> None:
        with self._lock:
            parts = dotted.split(".")
            cur = self.data
            for part in parts[:-1]:
                nxt = cur.get(part)
                if not isinstance(nxt, dict):
                    nxt = {}
                    cur[part] = nxt
                cur = nxt
            cur[parts[-1]] = value
        if save:
            self.save()
