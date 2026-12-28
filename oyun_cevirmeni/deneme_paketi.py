"""Deneme paketi: bir sorunu bildirirken gerekecek her şey tek zip dosyasında.

⚙ Ayarlar > Bilgisayar > "Deneme paketi hazırla" günlüğü (oyun_cevirmeni.log), performans raporunu
(performans_raporu.txt) ve 'tani' klasörünü program klasöründe deneme_paketi_<tarih>_<saat>.zip dosyasında toplar ve
dosyayı Gezgin'de gösterir. Hiçbir yere göndermez.

PAKETE GİRENLER
  - günlük dosyası ve (varsa) önceki iki günlük (.1, .2)
  - performans raporu (paket hazırlanırken yeniden yazılır)
  - 'tani' klasöründeki kayıtlar (kara kutu .bin, okuma dökümleri .json/.jpg/.png/.txt); en yenisinden başlanır,
    toplamı TANI_LIMIT'i geçerse eskiler alınmaz (kaç dosyanın alınmadığı icindekiler.txt'ye yazılır)
  - ayarlar_ozet.json: ayarların bir kopyası; adı anahtar, şifre, belirteç ya da web kancası çağrıştıran her değer
    "(gizlendi)" diye yazılır
  - icindekiler.txt: sürüm, saat ve dosya listesi
PAKETE GİRMEYENLER (hiçbir koşulda): ayarlar.json'ın kendisi, çeviri belleği (ceviri_onbellek.json), modeller,
.env ve ayar.txt gibi dosyalar. Yalnızca yukarıda sayılan, adı ve yeri belli dosyalar eklenir; klasör taranıp
"ne varsa" alınmaz.

Program klasöründe en yeni KEEP paket durur; daha eskileri yeni paket hazırlanınca silinir (her denemede bir paket
hazırlanırsa klasör büyüyüp gitmesin). Yalnızca adı tam olarak deneme_paketi_<tarih>_<saat>.zip olan dosyalar."""
from __future__ import annotations

import copy
import json
import logging
import re
import time
import zipfile
from pathlib import Path

from . import edition

log = logging.getLogger("oyun_cevirmeni.deneme_paketi")

PREFIX = "deneme_paketi_"
KEEP = 5                      # program klasöründe duran en yeni paket sayısı
_OWN_NAME = re.compile(r"deneme_paketi_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}\.zip")
TANI_LIMIT = 300 * 1024 * 1024
TANI_SUFFIXES = (".bin", ".json", ".jpg", ".jpeg", ".png", ".txt")
HIDDEN = "(gizlendi)"
_SECRET = re.compile(r"key|token|secret|passw|parola|sifre|şifre|webhook|kanca|anahtar|auth|cookie|proxy", re.IGNORECASE)
_NEVER = frozenset({".env", "ayar.txt", "ayarlar.json", "ceviri_onbellek.json",
                    "bulunan_adlar.json"})      # (hangi oyunların oynandığını gösterir; pakete girmez)


def sanitize(data):
    """Ayarların kopyası; adı gizli bilgi çağrıştıran dolu değerler gizlenir (iç içe sözlüklerde de)."""
    if isinstance(data, dict):
        out = {}
        for key, value in data.items():
            if _SECRET.search(str(key)) and not isinstance(value, (dict, list)) and value not in ("", None, False, 0):
                out[key] = HIDDEN
            else:
                out[key] = sanitize(value)
        return out
    if isinstance(data, list):
        return [sanitize(v) for v in data]
    return copy.deepcopy(data)


def _tani_files(folder: Path, limit: int) -> tuple[list[Path], int]:
    """(alınacak dosyalar, sınır yüzünden alınmayanların sayısı); en yeni dosya önce."""
    if not folder.is_dir():
        return [], 0
    items = []
    for path in folder.rglob("*"):
        try:
            if path.is_file() and not path.is_symlink() and path.suffix.lower() in TANI_SUFFIXES \
                    and path.name.lower() not in _NEVER:
                st = path.stat()
                items.append((st.st_mtime, st.st_size, path))
        except OSError:
            continue
    items.sort(key=lambda it: -it[0])
    taken, total, skipped = [], 0, 0
    for _mtime, size, path in items:
        if total + size > limit and taken:
            skipped += 1
            continue
        taken.append(path)
        total += size
    return sorted(taken), skipped


def prune(app_dir: Path, keep: int = KEEP) -> int:
    """Program klasöründeki eski deneme paketlerini siler (en yeni keep tanesi kalır); silinenlerin sayısı.
    Adındaki tarih-saat sırasına bakılır; adı bu kalıba uymayan dosyaya dokunulmaz."""
    try:
        own = sorted(p for p in Path(app_dir).iterdir() if p.is_file() and _OWN_NAME.fullmatch(p.name))
    except OSError:
        return 0
    removed = 0
    for path in own[:-keep] if keep > 0 else []:
        try:
            path.unlink()
            removed += 1
        except OSError:
            log.debug("Eski deneme paketi silinemedi: %s", path.name, exc_info=True)
    return removed


def build(app_dir: Path, settings: dict, version: str, log_path: Path | None = None,
          report_path: Path | None = None, now: float | None = None, tani_limit: int = TANI_LIMIT,
          notes: list[str] | None = None) -> tuple[Path, dict]:
    """Paketi yazar: (zip dosyasının yolu, {"dosya": sayı, "bayt": toplam, "alinmayan": sayı, "silinen": sayı}).
    notes: icindekiler.txt'nin başına yazılacak satırlar (kurulum yerinin türü, bu oturumda canlı çeviri
    açıldı mı, FPS deneyi yapıldı mı)."""
    app_dir = Path(app_dir)
    now = time.time() if now is None else now
    stamp = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime(now))
    target = app_dir / f"{PREFIX}{stamp}.zip"
    tmp = target.with_suffix(".tmp")
    entries: list[tuple[str, Path]] = []
    if log_path is not None:
        for extra in ("", ".1", ".2"):
            path = Path(str(log_path) + extra)
            if path.is_file():
                entries.append((path.name, path))
    if report_path is not None and Path(report_path).is_file():
        entries.append((Path(report_path).name, Path(report_path)))
    tani, skipped = _tani_files(app_dir / "tani", tani_limit)
    for path in tani:
        entries.append(("tani/" + path.relative_to(app_dir / "tani").as_posix(), path))
    lines = [f"{edition.NAME} {version} — deneme paketi", time.strftime("%d.%m.%Y %H:%M:%S", time.localtime(now)), ""]
    total = count = 0
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for name, path in entries:
            if path.name.lower() in _NEVER:
                continue
            try:
                # (.jpg/.png zaten sıkıştırılmış: yeniden sıkıştırmak yalnızca zaman alır)
                kind = zipfile.ZIP_STORED if path.suffix.lower() in (".jpg", ".jpeg", ".png") else zipfile.ZIP_DEFLATED
                zf.write(path, name, compress_type=kind)
                size = path.stat().st_size
            except OSError as exc:                # (o sırada yazılan/silinen dosya: paket yine de hazırlanır)
                lines.append(f"  ALINAMADI  {name}  ({exc.__class__.__name__})")
                continue
            total += size
            count += 1
            lines.append(f"  {size:>12,d}  {name}".replace(",", "."))
        zf.writestr("ayarlar_ozet.json", json.dumps(sanitize(settings), ensure_ascii=False, indent=2))
        lines.insert(3, f"{count} dosya, {total / (1024 * 1024):.1f} MB (sıkıştırılmadan)"
                        + (f"; tanı klasöründeki {skipped} eski dosya sığmadığı için alınmadı" if skipped else ""))
        lines.insert(4, "")
        extra = [str(n).replace("\r", " ").replace("\n", " ") for n in (notes or []) if str(n).strip()]
        if extra:
            lines[5:5] = ["BU OTURUM"] + [f"  {n}" for n in extra] + ["", "DOSYALAR"]
        zf.writestr("icindekiler.txt", "\r\n".join(lines) + "\r\n")
    tmp.replace(target)
    removed = prune(app_dir)
    log.info("Deneme paketi hazırlandı: %s (%d dosya, %.1f MB)%s", target.name, count, total / (1024 * 1024),
             f"; {removed} eski paket silindi" if removed else "")
    return target, {"dosya": count, "bayt": total, "alinmayan": skipped, "silinen": removed}
