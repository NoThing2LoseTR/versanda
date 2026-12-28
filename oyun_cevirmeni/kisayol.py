"""Simgeli "Versanda" kısayolları: kurulum klasöründe ve Başlat menüsünde.

Programı açan dosya Versanda.bat'tır; Windows .bat dosyasına simge veremez, başka programlar (uygulama rafları) onu
çark simgeli bir komut dosyası olarak gösterir. Ad ve simge ancak kısayolda (.lnk) durur.

Masaüstü kısayolunu kur.bat kendisi koyar. Buradaki ikisi ona EK:
  - <kurulum klasörü>\\Versanda.lnk
  - Başlat menüsü > Programlar > Versanda.lnk
kur.bat son adımda `python -m oyun_cevirmeni.kisayol` çalıştırır. Programın içinden güncelleyenlerde kur.bat çalışmaz:
program açılışta eksik olanı bir kez kendisi koyar (bkz. ensure_once).

ESKİ DÜZEN: eski paketlerde programı baslat.bat açardı, yanında hata_ayikla.bat ve ocr_dilleri_kur.bat dururdu
(OLD_FILES). Bunların işi Versanda.bat ile kur.bat'a taşındı. Eski bir kurulumun üstüne yeni sürüm gelince kısayollar
(masaüstündeki de) Versanda.bat'ı gösterecek biçimde yenilenir, eski üç dosya ANCAK ondan sonra silinir (bkz. retire):
kısayollar yenilenemediyse eski dosyalar kalır, çünkü kısayollar hâlâ onları gösteriyor olabilir.

Kısayolu Windows'un kendi aracı yazar (WScript.Shell; kur.bat'taki satırla aynı yol). Klasör adı komut satırına değil
ortam değişkenine konur: tırnak, boşluk, Türkçe harf sorun çıkarmasın. Windows dışında hiçbir şey yapılmaz; hiçbir hata
kurulumu ya da programı durdurmaz (program Versanda.bat ile yine açılır).

Komut Windows dışında yalnızca PowerShell'in yazım denetiminden ve sahte bir kısayol nesnesiyle geçirilebilir; gerçek
deneme Windows'ta yapılır."""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
from pathlib import Path

from . import __version__, edition

log = logging.getLogger(__name__)

LINK = edition.NAME + ".lnk"
TARGET = edition.NAME + ".bat"         # programı açan dosya (guncelle.LAUNCHER ile aynı)
OLD_TARGET = "baslat.bat"              # eski düzende programı açan dosya
OLD_FILES = (OLD_TARGET, "hata_ayikla.bat", "ocr_dilleri_kur.bat")
ICON = "oyun_cevirmeni\\veri\\" + edition.ICON_FILE
PLACES = ("klasor", "baslat")          # kurulum klasörü, Başlat menüsü
FLAG = "ui.shortcuts_made"             # ayarlar.json: açılıştaki tek deneme yapıldı
TRIED = "ui.layout_tried"              # ayarlar.json: eski düzenin dosyalarını kaldırma bu sürümde denendi
TIMEOUT_S = 30.0
NO_WINDOW = 0x08000000                 # CREATE_NO_WINDOW: program açıkken siyah pencere yanıp sönmesin

# Tek tırnaklı yazılar dışında tırnak YOK (komut satırına tek parça olarak gider). Yollar ortam değişkenlerinden okunur.
# Son bölüm: masaüstündeki kısayol VARSA ve bu klasördeki eski başlatma dosyasını gösteriyorsa yenisine çevrilir
# (başka yeri gösteren ya da olmayan kısayola dokunulmaz).
SCRIPT = (
    "$ErrorActionPreference='Stop'; $k=$env:VERSANDA_KOK; $n=$env:VERSANDA_AD; $y=@(); "
    "if ($env:VERSANDA_KLASOR -eq '1') { $y+=$k }; "
    "if ($env:VERSANDA_BASLAT -eq '1') { $y+=[Environment]::GetFolderPath('Programs') }; "
    "$w=New-Object -ComObject WScript.Shell; $h=0; $t=(Join-Path $k $env:VERSANDA_HEDEF); "
    "foreach ($p in $y) { try { $s=$w.CreateShortcut((Join-Path $p ($n+'.lnk'))); "
    "$s.TargetPath=$t; $s.WorkingDirectory=$k; "
    "$s.IconLocation=(Join-Path $k $env:VERSANDA_SIMGE); $s.WindowStyle=7; $s.Description=$n; $s.Save() } "
    "catch { $h=1 } }; "
    "if ($env:VERSANDA_ESKI) { try { $o=(Join-Path ([Environment]::GetFolderPath('Desktop')) ($n+'.lnk')); "
    "if (Test-Path -LiteralPath $o) { $s=$w.CreateShortcut($o); "
    "if ($s.TargetPath -ieq (Join-Path $k $env:VERSANDA_ESKI)) { $s.TargetPath=$t; $s.Save() } } } "
    "catch { $h=1 } }; exit $h"
)


def start_menu(env=None) -> Path | None:
    """Başlat menüsünün Programlar klasörü (kullanıcınınki). Bilinemiyorsa None."""
    root = (os.environ if env is None else env).get("APPDATA")
    return Path(root) / "Microsoft" / "Windows" / "Start Menu" / "Programs" if root else None


def missing(app_dir, env=None, exists=os.path.exists) -> list[str]:
    """Kısayolu eksik olan yerler (PLACES sırasıyla). Başlat menüsünün yeri bilinemiyorsa o yer sayılmaz."""
    out = []
    if not exists(str(Path(app_dir) / LINK)):
        out.append("klasor")
    menu = start_menu(env)
    if menu is not None and not exists(str(menu / LINK)):
        out.append("baslat")
    return out


def create(app_dir, places=PLACES, run=subprocess.run, platform: str | None = None, env=None) -> bool:
    """Kısayolları yazar (var olanın üstüne); masaüstündeki kısayol bu klasörün eski başlatma dosyasını gösteriyorsa
    onu da yenisine çevirir. True: hepsi yazıldı. Windows değilse, yer verilmediyse, programı açan dosya
    (Versanda.bat) yoksa ya da komut başarısızsa False."""
    if (sys.platform if platform is None else platform) != "win32":
        return False
    places = [p for p in PLACES if p in places]
    root = Path(app_dir)
    if not places or not (root / TARGET).is_file():
        return False
    vars_ = dict(os.environ if env is None else env)
    vars_.update({"VERSANDA_KOK": str(root), "VERSANDA_AD": edition.NAME, "VERSANDA_HEDEF": TARGET,
                  "VERSANDA_ESKI": OLD_TARGET, "VERSANDA_SIMGE": ICON,
                  "VERSANDA_KLASOR": "1" if "klasor" in places else "0",
                  "VERSANDA_BASLAT": "1" if "baslat" in places else "0"})
    try:
        done = run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", SCRIPT], env=vars_,
                   capture_output=True, timeout=TIMEOUT_S, creationflags=NO_WINDOW)
    except Exception as exc:  # noqa: BLE001 — PowerShell yok, zaman aşımı…: kısayol bir kolaylık
        log.debug("Kısayol oluşturulamadı: %s", exc)
        return False
    return getattr(done, "returncode", 1) == 0


def fill(app_dir, create=create, missing=missing) -> bool:
    """Eksik kısayolları koyar. True: kondu (eksik yoksa ya da konamadıysa False)."""
    try:
        lacking = missing(app_dir)
        if not lacking:
            return False
        made = bool(create(app_dir, lacking))
        log.info("Kısayollar (%s): %s", ", ".join(lacking), "kondu" if made else "konamadı")
        return made
    except Exception:  # noqa: BLE001
        log.debug("Kısayollar denetlenemedi", exc_info=True)
        return False


def stale(app_dir) -> list[str]:
    """Eski düzenden kalan dosyalar (OLD_FILES sırasıyla). Programı açan yeni dosya (Versanda.bat) yoksa boş liste:
    o kurulum hâlâ eski düzendedir, kısayolları baslat.bat'ı gösterir; hiçbir şeye dokunulmaz."""
    root = Path(app_dir)
    if not (root / TARGET).is_file():
        return []
    return [name for name in OLD_FILES if (root / name).is_file()]


def sweep(app_dir, remove=os.remove) -> list[str]:
    """Eski düzenden kalan dosyaları siler; silinenleri döndürür. Kısayollar yenilendikten SONRA çağrılır."""
    gone = []
    for name in stale(app_dir):
        try:
            remove(str(Path(app_dir) / name))
            gone.append(name)
        except OSError as exc:
            log.debug("Eski dosya silinemedi (%s): %s", name, exc)
    return gone


def retire(app_dir, create=create, sweep=sweep) -> list[str]:
    """Eski düzeni kaldırır: kısayolları Versanda.bat'ı gösterecek biçimde yeniden yazar, ANCAK yazılabildiyse eski
    dosyaları siler. Silinenleri döndürür (yapılacak iş yoksa ya da kısayollar yazılamadıysa boş liste)."""
    try:
        if not stale(app_dir):
            return []
        if not create(app_dir):
            log.info("Eski düzenin dosyaları yerinde bırakıldı: kısayollar yenilenemedi")
            return []
        gone = sweep(app_dir)
        log.info("Eski düzenin dosyaları kaldırıldı: %s", ", ".join(gone) or "-")
        return gone
    except Exception:  # noqa: BLE001
        log.debug("Eski düzen kaldırılamadı", exc_info=True)
        return []


def _spawn(job) -> None:
    threading.Thread(target=job, name="kisayol", daemon=True).start()


def ensure_once(cfg, app_dir, job=None, spawn=_spawn, platform: str | None = None) -> bool:
    """Program açılışında, arka planda (PowerShell'in açılması bir saniye sürebilir; pencereler onu beklemez):

    - Eski düzenden dosya kaldıysa (bkz. stale) eski düzen kaldırılır (retire). Her program sürümünde BİR KEZ denenir:
      komut bu bilgisayarda çalışmıyorsa her açılışta yeniden denenmez.
    - Yoksa eksik kısayol konur. Yalnızca BİR KEZ denenir, deneme ayarlara ÖNCE yazılır: kullanıcı kısayolu sonradan
      silerse geri gelmez.
    True: bir deneme başlatıldı."""
    if (sys.platform if platform is None else platform) != "win32":
        return False
    if stale(app_dir) and cfg.get(TRIED) != __version__:
        cfg.set(TRIED, __version__)
        cfg.set(FLAG, True)                    # (retire kısayolları da yazar)
        spawn(job if job is not None else (lambda: retire(app_dir)))
        return True
    if cfg.get(FLAG):
        return False
    cfg.set(FLAG, True)
    spawn(job if job is not None else (lambda: fill(app_dir)))
    return True


def main(argv=None, create=create, sweep=sweep, say=print) -> int:
    """kur.bat'ın çağırdığı adım. Dönüş kodu hep 0: kısayol konamasa da kurulum tamamdır."""
    app_dir = Path(__file__).resolve().parent.parent
    if create(app_dir):
        say(f"  Program klasörüne ve Başlat menüsüne \"{edition.NAME}\" kısayolu kondu.")
        gone = sweep(app_dir)
        if gone:
            say("  Eski düzenden kalan dosyalar kaldırıldı: " + ", ".join(gone) + ".")
    else:
        say(f"  UYARI: Klasör ve Başlat menüsü kısayolu konamadı. Program yine açılır: masaüstündeki "
            f"\"{edition.NAME}\" ya da bu klasördeki \"{TARGET}\".")
    return 0


if __name__ == "__main__":
    sys.exit(main())
