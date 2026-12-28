"""kur.bat'ın çağırdığı kurulum adımı: bilgisayarı tanır, yandaki eski kurulumdan ayarları ve çeviri modelini alır, ekran
yakalama paketlerini ve çevrim dışı çeviri modelini kurar."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

# Yan yana durabilecek eski kurulum (bkz. borrow): "OyunCevirmeni" bu programın ilk klasör adıdır.
# C:\Versanda'nın yanındaki C:\OyunCevirmeni böylece bulunur ve ayarlar, sözlük, çeviri belleği oradan alınır.
SIBLINGS = ("OyunCevirmeni",)
OLD_FOLDER = "OyunCevirmeni"
# Eski kurulumdan alınan dosyalar (yalnızca burada olmayanlar): ayarlar, çeviri belleği; kullanıcının oyun
# sözlüğü ve programın oyunlarda bulduğu adlar
BORROWED_FILES = ("ayarlar.json", "ceviri_onbellek.json", "oyun_sozlugu.txt", "bulunan_adlar.json")
COPY_SPARE_BYTES = 1 << 30      # model kopyalandıktan sonra diskte en az bu kadar yer kalmalı

# Canlı çevirinin ekran yakalaması (yakala_wgc.py) ve FPS deneyinin WGC (Windows Graphics Capture) adımları
# için paketler: dxcam 0.3.0'ın "winrt" arka ucunun yazıldığı
# sürümler, tam sürüm numarasıyla. Programın ortamına DEĞİL, program klasöründeki WGC_DIR klasörüne kurulur: program
# Windows OCR için winrt paketlerinin başka bir sürümünü kullanıyor olabilir; aynı ortama kurmak ("winrt-runtime"
# sürümü değişir) OCR'ı bozabilirdi. Bu klasörü yalnızca deneyin yardımcı süreci yükler (deney_wgc.py).
WGC_DIR = "wgc_paketleri"
WGC_PACKAGES = tuple(f"{name}==3.2.1" for name in (
    "winrt-runtime", "winrt-Windows.Foundation", "winrt-Windows.Foundation.Collections", "winrt-Windows.Graphics",
    "winrt-Windows.Graphics.Capture", "winrt-Windows.Graphics.Capture.Interop", "winrt-Windows.Graphics.DirectX",
    "winrt-Windows.Graphics.DirectX.Direct3D11", "winrt-Windows.Graphics.DirectX.Direct3D11.Interop"))


def monitor_count() -> int:
    if os.name != "nt":
        return 1
    try:
        import ctypes
        return max(1, int(ctypes.windll.user32.GetSystemMetrics(80)))  # SM_CMONITORS
    except Exception:
        return 1


# Kurulum adımları: ekran yakalama (DXGI), çevrim dışı çeviri modeli (internet yokken de çevirebilmek için), canlı
# çevirinin ekran yakalaması ve FPS deneyinin WGC adımları (küçük)
STEPS = ("dxcam", "ceviri", "wgc")


def _tree_bytes(folder: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(folder):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))     # (bağlantının gösterdiği dosyanın boyu)
            except OSError:
                pass
    return total


def _copy_model(src: Path, target: Path) -> None:
    """Model klasörünü (Hugging Face önbellek düzeni) kopyalar: "snapshots" ve "refs". Dosyalar bağlantıysa
    (Windows'ta geliştirici kipi açıkken öyle iner) gösterdikleri dosya kopyalanır; aynı içeriği ikinci kez tutan
    "blobs" kopyalanmaz. Yarım kalan kopya model sanılmasın diye önce geçici ada kopyalanır."""
    tmp = target.with_name(target.name + ".kopyalaniyor")
    if tmp.exists():
        shutil.rmtree(tmp)
    try:
        for part in ("snapshots", "refs"):
            if (src / part).is_dir():
                shutil.copytree(src / part, tmp / part)
        if not (tmp / "snapshots").is_dir():
            raise OSError("kaynakta model dosyası yok")
        os.replace(tmp, target)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def old_places(env=None) -> list[Path]:
    """Programın eski adıyla kurulmuş olabileceği iki yer: C:\\OyunCevirmeni ve (C'ye yazılamayan
    bilgisayarda) kullanıcının uygulama verileri klasöründeki OyunCevirmeni."""
    env = os.environ if env is None else env
    out = []
    drive = str(env.get("SystemDrive") or "").strip()
    if drive:
        out.append(Path(drive + os.sep) / OLD_FOLDER)
    local = str(env.get("LOCALAPPDATA") or "").strip()
    if local:
        out.append(Path(local) / OLD_FOLDER)
    return out


def borrow(app_dir, say=print, near=None, env=None) -> list[str]:
    """Yan yana duran eski adlı kurulumdan (OyunCevirmeni) ayarları, çeviri belleğini
    ve çeviri modelini alır: aynı şeyler yeniden ayarlanmasın, aynı model (0,65 GB) yeniden indirilmesin.
    Yalnızca BURADA OLMAYAN kopyalanır; kaynağa dokunulmaz. Alınanları döndürür ("ad ← klasör").

    Program artık hep C:\\OyunCevirmeni'ne kurulur; eski kurulum ise çoğu kez zip'in açıldığı yerin
    yanındadır. `near` (kur.bat'ın çalıştırıldığı klasör) verilirse ONUN yanındakilere de bakılır."""
    from .yerel_ceviri import REPOS, shared_model_dir

    app_dir = Path(app_dir)
    bases = [app_dir.parent]
    if near:
        bases.append(Path(near).parent)
    candidates = [base / name for base in bases for name in SIBLINGS]
    try:
        candidates += old_places(env)             # eski adla kurulu sürüm başka sürücüde de olabilir
    except Exception:  # noqa: BLE001
        pass
    sources: list[Path] = []
    for folder in candidates:
        try:
            if folder.resolve() != app_dir.resolve() and (folder / "oyun_cevirmeni").is_dir():
                sources.append(folder)        # (aynı klasör iki yoldan gelebilir: zararsız, var olan kopyalanmaz)
        except OSError:
            continue
    taken: list[str] = []
    if not sources:
        return taken
    # Ayarlar (eski kurulumdan gelen dosya ilk açılışta güncellenir: config.migrate) ve
    # ekrandaki oyun yazılarının çeviri belleği
    for name in BORROWED_FILES:
        target = app_dir / name
        if target.exists():
            continue
        for folder in sources:
            if (folder / name).is_file():
                try:
                    tmp = target.with_name(name + ".kopyalaniyor")
                    shutil.copyfile(folder / name, tmp)
                    os.replace(tmp, target)
                    taken.append(f"{name} ← {folder.name}")
                except OSError as exc:
                    say(f"  UYARI: {name} kopyalanamadı ({exc}).")
                break
    # Çeviri modeli. (Klasör yolunda Türkçe harf varsa modeller zaten ortak yerde durur: yerel_ceviri.model_cache_dir)
    if not str(app_dir).isascii():
        return taken
    translation = {"models--" + repo.replace("/", "--") for repo in REPOS}
    shared = shared_model_dir()
    if shared is not None and any((shared / name / "snapshots").is_dir() for name in translation):
        return taken                              # model ortak klasörde hazır: 650 MB boşuna kopyalanmaz
    dest = app_dir / "modeller"
    for folder in sources:
        try:
            items = sorted(p for p in (folder / "modeller").iterdir() if p.is_dir() and p.name.startswith("models--"))
        except OSError:
            continue
        for item in items:
            if item.name.endswith(".kopyalaniyor") or (dest / item.name).exists():
                continue
            if item.name not in translation:
                continue                          # (çeviri modeli olmayan klasör: burada gerekmez)
            try:
                size = _tree_bytes(item / "snapshots")
                dest.mkdir(parents=True, exist_ok=True)
                if size <= 0 or shutil.disk_usage(dest).free < size + COPY_SPARE_BYTES:
                    continue                      # (boş klasör ya da yer yok: gerekirse indirilir)
                say(f"  Model kopyalanıyor ({size / 1048576:.0f} MB, {folder.name} klasöründen): {item.name}")
                _copy_model(item, dest / item.name)
                taken.append(f"{item.name} ← {folder.name}")
            except OSError as exc:
                say(f"  UYARI: {item.name} kopyalanamadı ({exc}); gerekirse indirilecek.")
    return taken


def pip_install(*packages: str) -> bool:
    print("  > pip install " + " ".join(packages))
    return subprocess.call([sys.executable, "-m", "pip", "install", *packages]) == 0


def wgc_installed(app_dir) -> bool:
    return (Path(app_dir) / WGC_DIR / "winrt" / "windows" / "graphics" / "capture").is_dir()


def install_wgc(app_dir, call=subprocess.call) -> bool:
    """WGC paketlerini program klasöründeki ayrı klasöre kurar (programın ortamına dokunmaz). Kuruluysa geçer."""
    if wgc_installed(app_dir):
        return True
    target = Path(app_dir) / WGC_DIR
    print(f"  > pip install --target {WGC_DIR} (9 paket)")
    # --no-warn-conflicts: pip, ayrı klasöre (--target) kurarken de "bu paketler programın ortamına kurulsaydı öteki
    # paketlerle çakışırdı" denetimini yapar ve kırmızı "ERROR: pip's dependency resolver does not currently take into
    # account…" satırları basar. Bir kurulumda 12 satır çıktı: ortamdaki winrt
    # 4.x paketleri ile klasöre kurulan 3.2.1. Yanlış alarm: ortam değişmez, kurulum başarılıdır (çıkış kodu 0; aynı
    # durum pip 26.3.1 ile yeniden üretildi, ortamdaki sürüm yerinde kaldı, "pip check" temiz). Ama kullanıcıyı
    # haklı olarak korkutur: bu seçenek o denetimi kapatır (pip 24.0'da da var).
    try:
        ok = call([sys.executable, "-m", "pip", "install", "--quiet", "--no-warn-conflicts", "--target", str(target),
                   *WGC_PACKAGES]) == 0
    except OSError:
        ok = False
    if not ok or not wgc_installed(app_dir):
        shutil.rmtree(target, ignore_errors=True)     # (yarım kurulum "kurulu" sanılmasın)
        return False
    print(f"  Tamam: ayrı klasöre kuruldu ({WGC_DIR}); programın kendi paketlerine dokunulmadı.")
    return True


# Ekran okuma (Windows OCR) dilleri: kur.bat eksik olanı kendisi kurar (ocr_dilleri_kur.bat ile aynı liste)
OCR_WANTED = ("en-US", "ru-RU", "de-DE")
EXIT_OCR_MISSING = 3            # "--ocr" sorusunun yanıtı: eksik dil var (kur.bat yönetici izniyle kurar)


def installed_ocr_languages() -> list[str] | None:
    """Windows'ta kurulu ekran okuma dilleri ("en-US", "tr", …); öğrenilemezse None."""
    try:
        from winrt.windows.media.ocr import OcrEngine
        return [str(lang.language_tag) for lang in OcrEngine.available_recognizer_languages]
    except Exception:  # noqa: BLE001 — paket kurulamamış, Windows dışı…
        return None


def missing_ocr_languages(installed, wanted=OCR_WANTED) -> list[str]:
    """İstenen dillerden kurulu olmayanlar. Windows dili bölgesiz de bildirir ("ru"): dilin kendisine bakılır."""
    have = {str(tag).split("-")[0].lower() for tag in installed or ()}
    return [tag for tag in wanted if tag.split("-")[0].lower() not in have]


def ocr_check(say=print, installed=None) -> int:
    """kur.bat'ın "--ocr" sorusu: ekran okuma dilleri tamam mı? 0: tamam; EXIT_OCR_MISSING: eksik var ya da
    öğrenilemedi (dil paketini kurmayı denemek zararsızdır: kurulu olana dokunmaz)."""
    have = (installed or installed_ocr_languages)()
    if have is None:
        say("  Kurulu ekran okuma dilleri öğrenilemedi.")
        return EXIT_OCR_MISSING
    missing = missing_ocr_languages(have)
    if missing:
        say(f"  Kurulu: {', '.join(have) or '-'} · eksik: {', '.join(missing)}")
        return EXIT_OCR_MISSING
    say(f"  Tamam (kurulu: {', '.join(have)}).")
    return 0


def main(argv=None) -> int:
    from . import edition, tanilama

    args = list(sys.argv[1:] if argv is None else argv)
    if "--ocr" in args:
        return ocr_check()
    # kur.bat, kurulumun başlatıldığı klasörü verir (program oradan taşındıysa; taşınmadıysa boştur)
    near = (args[args.index("--baslangic") + 1].strip() or None) if "--baslangic" in args[:-1] else None
    diag = tanilama.diagnose(monitor_count())
    print(f"{edition.NAME} kuruluyor.")
    print("Bilgisayarınız:")
    for line in tanilama.report_lines(diag):
        print(f"  - {line}")
    try:
        taken = borrow(Path(__file__).resolve().parent.parent, near=near)
    except Exception as exc:  # noqa: BLE001 — kopyalama bir kolaylık; kurulumu durdurmamalı
        print(f"  (Yandaki kurulumdan kopyalama yapılamadı: {exc})")
        taken = []
    if taken:
        print("Yandaki kurulumdan alındı (yeniden indirilmeyecek / ayarlanmayacak):")
        for line in taken:
            print(f"  - {line}")
        if any(line.endswith("← " + OLD_FOLDER) for line in taken):
            # programın adı değişti: eski adla kurulu sürümün klasörü yerinde durur
            print(f"  Eski adla ({edition.OLD_NAME}) kurulu sürümün ayarları buraya alındı. O sürümün klasörü "
                  f"(\"{OLD_FOLDER}\") yerinde duruyor: {edition.NAME} düzgün çalışıyorsa o klasörü silebilirsiniz.")
    for step in STEPS:
        if step == "dxcam":
            print("Tam ekran yakalama modülü (DXGI) kuruluyor...")
            if not pip_install("dxcam"):
                print("UYARI: dxcam kurulamadı; ekran görüntüsü için yedek yöntem kullanılacak.")
        elif step == "wgc":
            print("Yeni ekran yakalama modülü (WGC: canlı çeviride FPS sayacı düşmesin diye) kuruluyor (küçük)...")
            if not install_wgc(Path(__file__).resolve().parent.parent):
                print("  UYARI: kurulamadı; canlı çeviri ekranı eski yöntemle (DXGI) yakalar, FPS deneyi WGC "
                      "adımlarını atlar. Programın çalışmasını etkilemez.")
        elif step == "ceviri":
            try:
                from .yerel_ceviri import LocalTranslator
                local = LocalTranslator({})                             # (ayar dosyasına dokunulmaz)
                ready = local.model_dir()
                if ready is not None:
                    # ortak klasörde ya da bu klasörde duruyor: "indiriliyor" yazısı yanıltmasın
                    print(f"Çevrim dışı çeviri modeli bu bilgisayarda hazır, yeniden indirilmeyecek:\n  {ready}")
                else:
                    print("Çevrim dışı çeviri modeli indiriliyor (yaklaşık 650 MB, bir kez)...")
                    print(f"  Tamam: {local.download()}")
            except Exception as exc:
                print(f"  UYARI: indirilemedi ({exc}). Program ilk açılışta yeniden dener; o zamana kadar "
                      "çeviriler çevrim içi (Google) yapılır.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
