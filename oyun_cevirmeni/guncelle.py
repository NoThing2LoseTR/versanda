"""Güncelleme programın içinden: indirilen sürüm zip'i seçilir, program kendini yeniler.

Amaç: kurulum ve güncelleme basit ve uğraşsız olsun. İlk kurulumdan sonra zip ve klasörle bir daha uğraşılmaz:
yeni sürümü program kendisi bulup indirir (bkz. guncelle_ag.py) ya da Ayarlar > Bilgisayar > Güncelleme'den
indirilmiş bir zip seçilir.

İki aşama:
  1) Program: zip'i denetler (inspect), içindeki program dosyalarını <program>/guncelleme/bekleyen klasörüne çıkarır
     (stage), ayrı bir süreç başlatır (launch) ve kapanır.
  2) O süreç (python -m oyun_cevirmeni.guncelle --uygula <klasör> --bekle <süreç no>): programın kapanmasını bekler,
     eski program dosyalarını yedek/program_<sürüm>_<tarih> klasörüne kopyalar, yenilerini yerine koyar (apply),
     paket listesi değiştiyse paketleri kurar ve programı yeniden açar. Yarıda bir hata olursa eski dosyalar yedekten
     geri konur.

Kullanıcının dosyalarına (ayarlar, çeviri belleği, oyun sözlüğü, kayıtlar, modeller, .venv) DOKUNULMAZ: zip'ten yalnızca
bilinen program dosyaları (ROOT_FILES ve oyun_cevirmeni/ altındakiler) alınır; başka her şey yok sayılır.

TAŞIMA da burada (relocate; kur.bat çağırır: python -m oyun_cevirmeni.guncelle --tasi <hedef>).
Program her zaman aynı klasöre kurulur: kur.bat nereden
çalıştırılırsa çalıştırılsın program C:\\Versanda klasörüne kopyalanır, kurulum
oradan sürer. Bu adım paketler
kurulmadan ÖNCE, bilgisayardaki Python ile çalışır: bu modül yalnızca Python'un kendi kitaplığını kullanır."""
from __future__ import annotations

import filecmp
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

# Zip'in içindeki klasör. Eski adlı zip'ler de kabul edilir (eski bir sürüme dönmek için).
TOPS = ("Versanda", "OyunCevirmeni")
TOP = TOPS[0]
PACKAGE = "oyun_cevirmeni"
LAUNCHER = "Versanda.bat"            # programı açan dosya (kısayollar bunu gösterir)
ROOT_FILES = ("BENIOKU.txt", "GECMIS.txt", "requirements.txt", "kur.bat", LAUNCHER)
# Eski düzenin dosyaları (numaraları 0.0'dan başlamayan eski paketlerde). Eski bir pakete dönülürse alınırlar, kurulu
# olanlar yedeklenir; yeni düzende kısayollar LAUNCHER'ı gösterecek biçimde yenilenince silinirler (bkz. kisayol.retire).
OLD_ROOT_FILES = ("baslat.bat", "hata_ayikla.bat", "ocr_dilleri_kur.bat")
REQUIRED = (PACKAGE + "/__init__.py", PACKAGE + "/__main__.py", PACKAGE + "/app.py", "requirements.txt", "kur.bat")
MAX_BYTES = 300 * 1024 * 1024        # paket ~40 MB açılır; bundan büyüğü başka bir şeydir
MAX_FILES = 400
STAGE_DIR, PENDING, MARK = "guncelleme", "bekleyen", "_surum.txt"
BACKUP_DIR, BACKUP_PREFIX, BACKUP_KEEP = "yedek", "program_", 3
WAIT_S = 30.0                        # programın kapanması en çok bu kadar beklenir
# Taşıma: kullanıcının dosyaları. USER_FILES iki klasörde de varsa ve farklıysa SORULMAZ: kur.bat'ın
# çalıştırıldığı klasördeki, hedeftekinin üstüne yazılır (hedefteki önce yedeklenir: MOVE_BACKUP). USER_DIRS'in yalnızca
# hedefte olmayan dosyaları eklenir. Kayıtlar, günlük, .venv taşınmaz.
USER_FILES = ("ayarlar.json", "ceviri_onbellek.json", "oyun_sozlugu.txt",
              "bulunan_adlar.json")       # programın oyunlarda bulduğu adlar (bkz. ad_bul.py)
USER_DIRS = ("yedek", "modeller")
MOVE_BACKUP = "tasinmadan-once_"
EXIT_PLACE, EXIT_FAILED = 1, 2                   # kur.bat bu sayılara "if errorlevel" ile bakar
BIG_COPY = 50 * 1024 * 1024          # bundan büyük kopya öncesinde "bekleyin" yazılır

_MODULE = re.compile(r"^" + PACKAGE + r"/[A-Za-z0-9_]+\.py$")
_DATA = re.compile(r"^" + PACKAGE + r"/veri/[A-Za-z0-9_][A-Za-z0-9_.\-]*$")
_VERSION = re.compile(r'^__version__ = "([^"\n]+)"', re.MULTILINE)
_VERSION_PARTS = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-([a-z]+)(\d+))?$")      # sonda, varsa: "-<aşama adı><sayı>"
_NO_SUFFIX = "~"                     # eki olmayan ad, aynı numaranın ekli adlarından SONRA gelir ("~" harflerden büyüktür)
# Sürüm numaraları 0.0'dan yeniden başladı (herkese açık ilk sürüm 0.0.1). Ondan önce dağıtılan paketler 4.x ve 5.x
# numaralarını, bir kısmı da sonunda bir aşama adını taşıyordu: hepsi yeni diziden ESKİ sayılır. Yeni dizi OLD_LINE'ın
# başına varmadan bu kural kaldırılmalıdır (denemeler hatırlatır), yoksa o sürüm de "eski" sayılır.
OLD_LINE = ((4, 0, 0), (5, 1, 1))


class UpdateError(Exception):
    """Güncelleme yapılamadı; yazısı kullanıcıya gösterilir."""


class BadPlace(UpdateError):
    """Taşıma: hedef klasör oluşturulamıyor ya da yazılamıyor (kur.bat ikinci yeri dener)."""


@dataclass
class Move:
    """Taşımanın sonucu (kur.bat'ın penceresine yazılır)."""
    dest: str
    version: str                        # kur.bat'ın çalıştırıldığı klasördeki sürüm
    was: str | None = None              # hedefte kurulu olan sürüm (kurulum yoksa None)
    program: str = "kuruldu"            # "kuruldu" | "güncellendi" | "aynı" | "dokunulmadı" (hedefteki daha yeni)
    carried: list[str] = field(default_factory=list)      # hedefe taşınan kullanıcı dosyaları / klasörleri
    replaced: list[str] = field(default_factory=list)     # hedeftekinin yerine geçenler (eskisi yedekte)
    kept: list[str] = field(default_factory=list)         # hedeftekinin kaldığı, buradakinin taşınmadığı dosyalar
    failed: list[str] = field(default_factory=list)       # kopyalanamayan kullanıcı dosyaları


@dataclass
class Offer:
    """Seçilen zip'in içindeki sürüm."""
    path: str
    version: str
    current: str
    relation: str                       # "yeni" | "aynı" | "eski" (kurulu sürüme göre)
    files: list[str] = field(default_factory=list)     # alınacak dosyalar (zip'teki klasöre göre, "/" ile)
    size: int = 0


def version_key(version: str) -> tuple:
    """Sürümleri sıralamak için. İlk öğe dizidir: eski dizinin paketleri (OLD_LINE aralığındaki numaralar ve aşama
    ekli adlar) 0, yenileri 1; böylece eski dizinin her paketi < 0.0.1 < 0.0.2 < 0.1.0. Aşama ekli adlar kendi
    aralarında ekin adına (abece sırasıyla), sonra sayısına göre sıralanır. Tanınmayan yazı ValueError."""
    m = _VERSION_PARTS.match((version or "").strip())
    if not m:
        raise ValueError(version)
    numbers = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    old = m.group(4) is not None or OLD_LINE[0] <= numbers <= OLD_LINE[1]
    return (0 if old else 1,) + numbers + (m.group(4) or _NO_SUFFIX, int(m.group(5) or 0))


def relation(new: str, current: str) -> str:
    try:
        a, b = version_key(new), version_key(current)
    except ValueError:
        return "yeni" if new != current else "aynı"     # (sıralanamayan sürüm adı: kullanıcı karar verir)
    return "yeni" if a > b else "aynı" if a == b else "eski"


def read_version(init_text: str) -> str | None:
    m = _VERSION.search(init_text or "")
    return m.group(1) if m else None


def installed_version(app_dir) -> str:
    try:
        return read_version((Path(app_dir) / PACKAGE / "__init__.py").read_text(encoding="utf-8")) or "?"
    except OSError:
        return "?"


def _wanted(rel: str) -> bool:
    return rel in ROOT_FILES or rel in OLD_ROOT_FILES or bool(_MODULE.match(rel)) or bool(_DATA.match(rel))


def _members(z: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    """Zip'teki program dosyaları: {klasöre göre ad: kayıt}. Tehlikeli adlar (.., sürücü, bağlantı) UpdateError."""
    out: dict[str, zipfile.ZipInfo] = {}
    for info in z.infolist():
        name = info.filename
        if "\\" in name or name.startswith("/") or ":" in name or ".." in name.split("/"):
            raise UpdateError("Bu zip güvenli değil (dosya adlarında klasör dışına çıkan yol var).")
        if (info.external_attr >> 16) & 0o170000 == 0o120000:
            raise UpdateError("Bu zip güvenli değil (içinde bağlantı dosyası var).")
        top = name.split("/", 1)[0]
        if info.is_dir() or top not in TOPS or "/" not in name:
            continue
        rel = name[len(top) + 1:]
        if _wanted(rel):
            if rel in out:
                raise UpdateError("Bu zip bozuk (aynı dosya iki kez geçiyor).")
            out[rel] = info
    return out


def inspect(zip_path, current: str) -> Offer:
    """Seçilen dosya bu programın sürüm paketi mi? Öyleyse içindeki sürümü verir; değilse UpdateError (nedeniyle)."""
    path = str(zip_path)
    try:
        with zipfile.ZipFile(path) as z:
            tops = {i.filename.split("/", 1)[0] for i in z.infolist() if "/" in i.filename} & set(TOPS)
            if len(tops) != 1:
                raise UpdateError("Bu zip Versanda'nın sürüm paketi değil (içinde \"Versanda\" klasörü yok). "
                                  "İndirdiğiniz Versanda_v….zip dosyasını seçin.")
            members = _members(z)
            missing = [name for name in REQUIRED if name not in members]
            if missing:
                raise UpdateError("Bu zip'te program dosyaları eksik (" + ", ".join(missing) + "): yeniden indirin.")
            size = sum(i.file_size for i in members.values())
            if len(members) > MAX_FILES or size > MAX_BYTES:
                raise UpdateError("Bu zip beklenenden çok büyük: Versanda'nın sürüm paketi değil.")
            version = read_version(z.read(members[PACKAGE + "/__init__.py"]).decode("utf-8", "replace"))
            if not version:
                raise UpdateError("Bu zip'teki sürüm okunamadı: yeniden indirin.")
            bad = z.testzip()
            if bad is not None:
                raise UpdateError("Zip dosyası bozuk (yarım inmiş olabilir): yeniden indirin.")
    except UpdateError:
        raise
    except (zipfile.BadZipFile, OSError, RuntimeError, ValueError, UnicodeError) as exc:
        raise UpdateError("Bu dosya açılamadı: zip değil ya da bozuk (yarım inmiş olabilir). "
                          f"({type(exc).__name__})") from exc
    return Offer(path, version, current, relation(version, current), sorted(members), size)


def describe(offer: Offer) -> str:
    """Kullanıcıya gösterilen yazı (Ayarlar > Bilgisayar > Güncelleme)."""
    tail = " Program kapanıp yeniden açılır; ayarlarınız, çeviri belleğiniz ve sözlüğünüz yerinde kalır."
    if offer.relation == "yeni":
        return f"Kurulu sürüm {offer.current} → yeni sürüm {offer.version}. \"Şimdi güncelle\"ye basın." + tail
    if offer.relation == "aynı":
        return (f"Bu, kurulu sürümün aynısı ({offer.version}). Dosyalar bozulduysa yeniden kurmak için "
                "\"Şimdi güncelle\"ye basın." + tail)
    return (f"DİKKAT: bu daha ESKİ bir sürüm ({offer.version}); kurulu olan {offer.current}. Eski sürüme dönmek "
            "istiyorsanız \"Şimdi güncelle\"ye basın." + tail)


def stage(offer: Offer, app_dir) -> Path:
    """Zip'teki program dosyalarını <program>/guncelleme/bekleyen klasörüne çıkarır (eskisini silerek)."""
    target = Path(app_dir) / STAGE_DIR / PENDING
    try:
        if target.exists():
            shutil.rmtree(target)
        target.mkdir(parents=True)
        with zipfile.ZipFile(offer.path) as z:
            members = _members(z)
            if sorted(members) != list(offer.files):
                raise UpdateError("Zip dosyası seçildikten sonra değişmiş: yeniden seçin.")
            inside = read_version(z.read(members[PACKAGE + "/__init__.py"]).decode("utf-8", "replace"))
            if inside != offer.version:               # aynı adlı, aynı dosyalı başka bir sürüm
                raise UpdateError("Zip dosyası seçildikten sonra değişmiş: yeniden seçin.")
            for rel, info in members.items():
                dest = target.joinpath(*rel.split("/"))
                dest.parent.mkdir(parents=True, exist_ok=True)
                data = z.read(info)
                if len(data) != info.file_size:
                    raise UpdateError("Zip dosyası bozuk: yeniden indirin.")
                dest.write_bytes(data)
        (target / MARK).write_text(offer.version, encoding="utf-8")
    except UpdateError:
        shutil.rmtree(target, ignore_errors=True)
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        shutil.rmtree(target, ignore_errors=True)
        raise UpdateError(f"Güncelleme dosyaları hazırlanamadı ({exc}). Diskte yer ve yazma izni var mı?") from exc
    return target


def _program_files(app_dir: Path) -> list[str]:
    """Kurulu programın dosyaları (yedeklenecek ve eskiyse silinecek olanlar), klasöre göre adlarıyla."""
    out = [name for name in ROOT_FILES + OLD_ROOT_FILES if (app_dir / name).is_file()]
    pkg = app_dir / PACKAGE
    out += sorted(f"{PACKAGE}/{p.name}" for p in pkg.glob("*.py") if p.is_file())
    data = pkg / "veri"
    if data.is_dir():
        out += sorted(f"{PACKAGE}/veri/{p.name}" for p in data.iterdir() if p.is_file())
    return out


def _staged_files(staged: Path) -> list[str]:
    out = []
    for p in sorted(staged.rglob("*")):
        rel = p.relative_to(staged).as_posix()
        if p.is_file() and rel != MARK and _wanted(rel):
            out.append(rel)
    return out


def requirements_changed(app_dir, staged) -> bool:
    """Yeni sürümün paket listesi kurulu olandan farklı mı (paketlerin yeniden kurulması gerekir)?"""
    try:
        new = (Path(staged) / "requirements.txt").read_bytes()
    except OSError:
        return False
    try:
        return new.split() != (Path(app_dir) / "requirements.txt").read_bytes().split()
    except OSError:
        return True


def _copy(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".yeni")
    shutil.copyfile(src, tmp)
    os.replace(tmp, dest)


def _prune_backups(root: Path) -> None:
    try:
        old = sorted((p for p in root.iterdir() if p.is_dir() and p.name.startswith(BACKUP_PREFIX)),
                     key=lambda p: p.stat().st_mtime)
        for p in old[:-BACKUP_KEEP]:
            shutil.rmtree(p, ignore_errors=True)
    except OSError:
        pass


def apply(app_dir, staged, say=print, stamp: str | None = None) -> tuple[str, str]:
    """Bekleyen dosyaları yerine koyar: (eski sürüm, yeni sürüm). Önce kurulu program dosyaları
    yedek/program_<sürüm>_<tarih> klasörüne kopyalanır; yarıda hata olursa oradan geri konur (UpdateError)."""
    app_dir, staged = Path(app_dir), Path(staged)
    new_files = _staged_files(staged)
    if any(name not in new_files for name in REQUIRED):
        raise UpdateError("Bekleyen güncelleme eksik: zip'i yeniden seçin.")
    old_version = installed_version(app_dir)
    try:
        new_version = (staged / MARK).read_text(encoding="utf-8").strip()
    except OSError:
        new_version = read_version((staged / PACKAGE / "__init__.py").read_text(encoding="utf-8")) or "?"
    _replace_program(app_dir, staged, new_files, old_version, say, stamp)
    shutil.rmtree(staged, ignore_errors=True)
    try:
        staged.parent.rmdir()
    except OSError:
        pass
    _prune_backups(app_dir / BACKUP_DIR)
    return old_version, new_version


def _replace_program(app_dir: Path, source: Path, new_files: list[str], old_version: str, say, stamp: str | None) -> None:
    """app_dir'deki program dosyalarını yedek/program_<sürüm>_<tarih> klasörüne kopyalar, source'takileri yerine koyar,
    yeni sürümde olmayan eski modülleri siler. Yarıda hata olursa yedekten geri koyar (UpdateError)."""
    stamp = stamp or time.strftime("%Y-%m-%d_%H-%M-%S")
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", old_version)
    backup = app_dir / BACKUP_DIR / f"{BACKUP_PREFIX}{safe}_{stamp}"
    old_files = _program_files(app_dir)
    try:
        for rel in old_files:
            _copy(app_dir.joinpath(*rel.split("/")), backup.joinpath(*rel.split("/")))
    except OSError as exc:
        shutil.rmtree(backup, ignore_errors=True)
        raise UpdateError(f"Eski sürüm yedeklenemedi ({exc}); hiçbir şey değiştirilmedi.") from exc
    if old_files:
        say(f"  Eski sürüm ({old_version}) yedeklendi: {BACKUP_DIR}\\{backup.name}")
    try:
        for rel in new_files:
            _copy(source.joinpath(*rel.split("/")), app_dir.joinpath(*rel.split("/")))
        for rel in old_files:                        # yeni sürümde olmayan eski program dosyası (yedekte duruyor)
            if rel not in new_files and rel.startswith(PACKAGE + "/"):
                app_dir.joinpath(*rel.split("/")).unlink()
    except Exception as exc:  # noqa: BLE001 — nedeni ne olursa olsun yarım kalan kurulum geri alınır
        say("  HATA: dosyalar yerine konamadı; eski sürüm geri yükleniyor…")
        failed = []
        for rel in new_files:                        # yeni gelen, eskide olmayan dosya geri alınır
            if rel not in old_files:
                try:
                    app_dir.joinpath(*rel.split("/")).unlink()
                except OSError:
                    pass
        for rel in old_files:
            try:
                _copy(backup.joinpath(*rel.split("/")), app_dir.joinpath(*rel.split("/")))
            except OSError:
                failed.append(rel)
        if failed:
            raise UpdateError(f"Güncelleme yarıda kaldı ({exc}) ve eski sürüm de geri yüklenemedi. Eski dosyalar "
                              f"şurada: {backup}. Programın zip'ini açıp dosyaları elle üzerine kopyalayın.") from exc
        if not old_files:                             # (taşıma, boş klasöre: geri yüklenecek eski sürüm yoktu)
            raise UpdateError(f"Program dosyaları kopyalanamadı ({exc}).") from exc
        raise UpdateError(f"Güncelleme yapılamadı ({exc}); eski sürüm ({old_version}) geri yüklendi.") from exc
    for cache in (app_dir / PACKAGE).rglob("__pycache__"):   # eski derlenmiş dosyalar: yenileri kendiliğinden oluşur
        shutil.rmtree(cache, ignore_errors=True)


def _same_files(installed: list[str], package: list[str]) -> bool:
    """Kurulu program dosyaları paketinkilerle aynı adlarda mı? Kuruluda fazladan duran eski düzen dosyaları
    (OLD_ROOT_FILES: kısayollar yenilenince silinecekler) fark sayılmaz: kur.bat her çalıştırıldığında program
    yeniden kopyalanıp yedeklenmesin."""
    extra = set(installed) - set(package)
    return set(package) <= set(installed) and extra <= set(OLD_ROOT_FILES)


def _same(a: Path, b: Path) -> bool:
    try:
        return a.stat().st_size == b.stat().st_size and filecmp.cmp(str(a), str(b), shallow=False)
    except OSError:
        return False


def _newer(a: Path, b: Path) -> bool:
    """a, b'den sonra mı değiştirilmiş? Öğrenilemezse True (buradaki dosya geçerli sayılır)."""
    try:
        return a.stat().st_mtime > b.stat().st_mtime
    except OSError:
        return True


def relocate(src, dest, data: str = "yeni", say=print, stamp: str | None = None) -> Move:
    """Programı src'den (kur.bat'ın çalıştırıldığı klasör) dest'e (C:\\Versanda) kopyalar.

    - Program dosyaları (bilinen dosyalar): hedefte kurulum yoksa kopyalanır; daha eski ya da aynı sürüm varsa önce
      yedeklenir (yedek/program_…), sonra yenilenir; hedefteki DAHA YENİYSE dokunulmaz (eski bir zip'in kur.bat'ı yeni
      kurulumu geri almasın). Yarıda hata olursa hedef eski hâline döner (UpdateError).
    - Kullanıcının dosyaları (USER_FILES): hedefte olmayan taşınır. İki yerde de var ve farklıysa SORULMAZ. data="yeni"
      (varsayılan): dosya dosya, SON DEĞİŞTİRİLEN geçerlidir. Buradaki daha yeniyse hedeftekinin ÜSTÜNE YAZILIR,
      hedeftekinin kopyası yedek/tasinmadan-once_… klasörüne alınır; hedefteki daha yeniyse (ya da aynı andaysa)
      kalır. Neden "hep buradaki" değil: yıllar önce açılmış bir zip klasöründen kur.bat yeniden çalıştırılırsa
      oradaki bayat ayarlar, her gün kullanılan kurulumun ayarlarının ve çeviri belleğinin üstüne yazılırdı. Yeni
      indirilen zip'te bu dosyalar hiç yoktur: olağan güncellemede hedeftekilere dokunulmaz.
    data="kaynak": hep buradaki; data="hedef": hep hedefteki.
      USER_DIRS: yalnızca hedefte olmayan dosyalar eklenir.
    - Kaynak klasörde hiçbir şey silinmez, değiştirilmez. Hedefe yazılamıyorsa BadPlace."""
    src, dest = Path(src), Path(dest)
    if data not in ("yeni", "kaynak", "hedef"):
        raise UpdateError(f"--veri yalnızca \"yeni\", \"kaynak\" ya da \"hedef\" olabilir (gelen: {data!r}).")
    new_files = _program_files(src)
    if any(name not in new_files for name in REQUIRED):
        raise UpdateError("Bu klasörde program dosyaları eksik: zip'i yeniden açın.")
    move = Move(str(dest), installed_version(src))
    try:
        dest.mkdir(parents=True, exist_ok=True)
        probe = dest / ".yazma_denemesi"
        probe.write_bytes(b"")
        probe.unlink()
    except OSError as exc:
        raise BadPlace(f"\"{dest}\" klasörüne yazılamıyor ({type(exc).__name__}).") from exc
    stamp = stamp or time.strftime("%Y-%m-%d_%H-%M-%S")
    old_files = _program_files(dest)
    if (dest / PACKAGE / "__init__.py").is_file():
        move.was = installed_version(dest)
    if move.was is not None and relation(move.version, move.was) == "eski":
        move.program = "dokunulmadı"
    elif _same_files(old_files, new_files) and all(_same(src.joinpath(*r.split("/")), dest.joinpath(*r.split("/")))
                                                   for r in new_files):
        move.program = "aynı"
    else:
        _replace_program(dest, src, new_files, move.was or "?", say, stamp)
        move.program = "güncellendi" if old_files else "kuruldu"
        _prune_backups(dest / BACKUP_DIR)
    for name in USER_FILES:
        here, there = src / name, dest / name
        if not here.is_file():
            continue
        try:
            if not there.is_file():
                _copy(here, there)
                move.carried.append(name)
            elif _same(here, there):
                continue
            elif data == "hedef" or (data == "yeni" and not _newer(here, there)):
                move.kept.append(name)
            else:
                _copy(there, dest / BACKUP_DIR / (MOVE_BACKUP + stamp) / name)
                _copy(here, there)
                move.replaced.append(name)
        except OSError:
            move.failed.append(name)
    todo = []                                         # (klasör, kaynak dosya, hedef dosya): hedefte OLMAYANLAR
    for folder in USER_DIRS:
        root = src / folder
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(root)
            if folder == BACKUP_DIR and rel.parts[0].startswith(BACKUP_PREFIX):
                continue                              # eski program yedekleri taşınmaz (yalnızca ayar yedekleri)
            target = dest / folder / rel
            if path.is_file() and not target.exists():
                todo.append((folder, path, target))
    try:
        size = sum(path.stat().st_size for _f, path, _t in todo)
    except OSError:
        size = 0
    if size > BIG_COPY:
        say(f"  Büyük dosyalar kopyalanıyor ({size // (1024 * 1024)} MB: indirilmiş çeviri modeli); bekleyin…")
    for folder, path, target in todo:
        try:
            _copy(path, target)
            if folder not in move.carried:
                move.carried.append(folder)
        except OSError:
            if folder not in move.failed:
                move.failed.append(folder)
    return move


def describe_move(move: Move) -> list[str]:
    """Taşımanın sonucu, kur.bat'ın penceresine yazılacak satırlar."""
    where = f"\"{move.dest}\""
    if move.program == "kuruldu":
        out = [f"Program {where} klasörüne kopyalandı (sürüm {move.version})."]
    elif move.program == "güncellendi" and move.was not in (None, "?", move.version):
        out = [f"{where} klasöründeki program güncellendi: {move.was} → {move.version}."]
    elif move.program == "güncellendi":
        out = [f"{where} klasöründeki program dosyaları yenilendi (sürüm {move.version})."]
    elif move.program == "aynı":
        out = [f"{where} klasöründe bu sürüm ({move.version}) zaten kurulu: program dosyaları yerinde."]
    else:
        out = [f"{where} klasöründe daha YENİ bir sürüm ({move.was}) kurulu: program dosyalarına dokunulmadı "
               f"(bu klasördeki sürüm {move.version})."]
    if move.carried:
        out.append("Bu klasördeki dosyalarınız da taşındı: " + ", ".join(move.carried) + ".")
    if move.replaced:
        out.append(f"{where} klasöründeki eski dosyalar yedeklendi ({BACKUP_DIR}\\{MOVE_BACKUP}…), yerlerine bu "
                   "klasördekiler kondu: " + ", ".join(move.replaced) + ".")
    if move.kept:
        out.append(f"{where} klasöründeki dosyalar daha yeni: onlar kaldı, bu klasördekiler TAŞINMADI: "
                   + ", ".join(move.kept) + ".")
    if move.failed:
        out.append("UYARI: şunlar kopyalanamadı (bu klasörde duruyor): " + ", ".join(move.failed) + ".")
    return out


def relocate_main(args, say=print, src=None) -> int:
    """kur.bat'ın çağırdığı adım: python -m oyun_cevirmeni.guncelle --tasi <hedef> [--veri yeni|kaynak|hedef]
    Çıkış: 0 tamam · 1 hedefe yazılamıyor (ikinci yer denenir) · 2 kopyalanamadı. Soru sorulmaz: --veri
    verilmezse iki yerde de olan ayar dosyalarından son değiştirilen geçerlidir (bkz. relocate)."""
    try:
        dest = args[args.index("--tasi") + 1]
        data = args[args.index("--veri") + 1] if "--veri" in args else "yeni"
    except IndexError:
        say("  HATA: --tasi <hedef klasör> [--veri yeni|kaynak|hedef]")
        return EXIT_FAILED
    src = Path(src) if src is not None else Path(__file__).resolve().parent.parent
    try:
        move = relocate(src, dest, data=data, say=say)
    except BadPlace as exc:
        say(f"  {exc}")
        return EXIT_PLACE
    except UpdateError as exc:
        say(f"  HATA: {exc}")
        return EXIT_FAILED
    except Exception as exc:  # noqa: BLE001 — kur.bat'ın penceresinde iz yerine anlaşılır bir satır kalsın
        say(f"  HATA: program kopyalanamadı ({type(exc).__name__}: {exc}).")
        return EXIT_FAILED
    for line in describe_move(move):
        say("  " + line)
    return 0


def _python(app_dir: Path, windowed: bool = False) -> str:
    exe = app_dir / ".venv" / "Scripts" / ("pythonw.exe" if windowed else "python.exe")
    return str(exe) if exe.is_file() else sys.executable


def launch(app_dir, staged, pid: int, popen=subprocess.Popen) -> None:
    """Dosyaları yerine koyacak ayrı süreci (kendi penceresinde) başlatır; program ardından kapanmalıdır."""
    app_dir = Path(app_dir)
    flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
    popen([_python(app_dir), "-m", PACKAGE + ".guncelle", "--uygula", str(staged), "--bekle", str(int(pid))],
          cwd=str(app_dir), creationflags=flags, close_fds=True)


def wait_for_exit(pid: int, timeout: float = WAIT_S) -> bool:
    """Program (süreç no) kapanana dek bekler; süre dolarsa False."""
    if pid <= 0:
        return True
    if sys.platform == "win32":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x00100000, False, int(pid))      # SYNCHRONIZE
        if not handle:
            return True                                   # süreç yok (kapanmış)
        try:
            return ctypes.windll.kernel32.WaitForSingleObject(handle, int(timeout * 1000)) == 0
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except OSError:
            return True
        time.sleep(0.1)
    return False


def install_packages(app_dir, call=subprocess.call) -> bool:
    return call([_python(Path(app_dir)), "-m", "pip", "install", "-r", "requirements.txt"], cwd=str(app_dir)) == 0


def start_program(app_dir, popen=subprocess.Popen) -> None:
    app_dir = Path(app_dir)
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    popen([_python(app_dir, windowed=True), "-m", PACKAGE], cwd=str(app_dir), creationflags=flags, close_fds=True)


def _pause() -> None:
    try:
        input("  Bu pencereyi kapatmak için Enter'a basın… ")
    except (EOFError, KeyboardInterrupt):
        pass


def main(argv=None, wait=wait_for_exit, packages=install_packages, restart=start_program, pause=_pause,
         say=print, app_dir=None) -> int:
    """İkinci aşama: python -m oyun_cevirmeni.guncelle --uygula <bekleyen klasör> --bekle <süreç no>"""
    args = list(sys.argv[1:] if argv is None else argv)
    if "--tasi" in args:                              # kur.bat'ın taşıma adımı: pencere bekletilmez
        return relocate_main(args, say=say, src=app_dir)
    if "--uygula" not in args:
        say("Bu modül programın içinden çalıştırılır (Ayarlar > Bilgisayar > Güncelleme).")
        return 2
    staged = Path(args[args.index("--uygula") + 1])
    pid = int(args[args.index("--bekle") + 1]) if "--bekle" in args else 0
    app_dir = Path(app_dir) if app_dir is not None else Path(__file__).resolve().parent.parent
    say("")
    say("  Versanda güncelleniyor. Bu pencereyi kapatmayın.")
    if not wait(pid, WAIT_S):
        say("  HATA: Program kapanmadı; güncelleme yapılmadı. Programı kapatıp yeniden deneyin.")
        pause()
        return 1
    need_packages = requirements_changed(app_dir, staged)
    try:
        old, new = apply(app_dir, staged, say=say)
    except Exception as exc:  # noqa: BLE001 — beklenmeyen hata da pencereyi yazısız kapatmasın, program geri açılsın
        say(f"  HATA: {exc}" if isinstance(exc, UpdateError) else
            f"  HATA: güncelleme yapılamadı ({type(exc).__name__}: {exc}).")
        try:
            restart(app_dir)
        except Exception as again:  # noqa: BLE001 — eski sürüm de açılamadıysa yazısı kalsın
            say(f"  Program açılamadı ({again}); {LAUNCHER} ile açın.")
        pause()
        return 1
    ok = True
    if need_packages:
        say("  Yeni sürümün paketleri kuruluyor (internet gerekir)…")
        try:
            ok = bool(packages(app_dir))
        except Exception as exc:  # noqa: BLE001
            say(f"  ({exc})")
            ok = False
        if not ok:
            say("  UYARI: paketler kurulamadı. Program açılmazsa program klasöründeki kur.bat dosyasını çalıştırın.")
    say(f"  Güncellendi: {old} → {new}. Program açılıyor…")
    try:
        restart(app_dir)
    except Exception as exc:  # noqa: BLE001
        say(f"  Program açılamadı ({exc}); {LAUNCHER} ile açın.")
        pause()
        return 1
    if not ok:
        pause()
    return 0


def run(argv=None, main=main, pause=_pause, say=print) -> int:
    """Pencere, beklenmeyen bir hatada yazısı okunmadan kapanmasın."""
    try:
        return main(argv)
    except Exception as exc:  # noqa: BLE001
        say(f"  BEKLENMEYEN HATA: {type(exc).__name__}: {exc}")
        say(f"  Program açılmazsa klasöründeki {LAUNCHER} ile açın; o da olmazsa kur.bat dosyasını çalıştırın.")
        pause()
        return 1


if __name__ == "__main__":
    sys.exit(run())
