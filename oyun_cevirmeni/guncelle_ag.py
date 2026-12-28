"""Yeni sürümü GitHub'dan denetleme ve indirme.

Program yeni sürümü kendisi bulur ve indirir: kullanıcı zip aramak, indirmek, seçmek zorunda kalmaz. Kurulumu
guncelle.py yapar (elle seçilen zip ile aynı yol).

Nasıl çalışır:
  1) Program küçük bir bildirim dosyasına bakar (edition.FEED → guncelleme.json): son sürümün adı, zip'in adresi,
     boyutu, SHA-256 özeti ve birkaç satır not. Program her açıldığında, açılış bittikten kısa süre sonra bir kez
     bakılır (automatic); Ayarlar > Bilgisayar > Güncelleme'deki düğmeyle istenince de.
  2) Oradaki sürüm kuruludan yeniyse kullanıcıya HABER VERİLİR. Hiçbir şey kendiliğinden inmez, kurulmaz: oyunun
     ortasında program kapanmasın, kullanıcının haberi olmadan dosya değişmesin.
  3) Kullanıcı "Yeni sürümü indir"e basınca zip <program>/guncelleme/indirilen klasörüne iner (download). Boyutu ya da
     özeti bildirimdekiyle aynı değilse dosya silinir. Sonrası elle seçilen zip ile aynıdır: guncelle.inspect, sonra
     "Şimdi güncelle" (stage + launch).

Güvenlik:
  - Bildirimin adresi programın içinde sabittir (edition.FEED); zip yalnızca aynı deponun iki yerinden inebilir
    (edition.download_prefixes: .../raw/indir/ ve .../releases/download/). Bildirim başka bir siteyi gösteremez.
  - Yalnızca https. İnen dosya özeti tutmuyorsa kurulmaz; tutuyorsa bile guncelle.inspect paketi ayrıca denetler.
  - Kapatılamayan (kullanıcıya söylenecek): güncelleme, GitHub hesabına güvenir. Hesabı ele geçiren biri bildirimi de
    zip'i de değiştirebilir. İmza olmadan bunun ötesine geçilemez.

edition.FEED None iken (depo henüz herkese açık değil) bu modül internete HİÇ bakmaz; arayüzde de görünmez.

Burada (denemelerde) internete çıkılmaz: bağlantı dışarıdan verilir (opener). Gerçek bağlantı Python'un kendi
kitaplığıdır (urllib): Windows'un sertifika deposunu ve vekil sunucu ayarını kendisi kullanır."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from . import edition, guncelle

log = logging.getLogger(__name__)

FEED_MAX = 64 * 1024                 # bildirim dosyası küçüktür; bundan büyüğü okunmaz
ZIP_MAX = 100 * 1024 * 1024          # sürüm paketi ~15 MB; bundan büyüğü başka bir şeydir
FEED_TIMEOUT_S = 10.0
ZIP_TIMEOUT_S = 30.0                 # her okuma için (bağlantı takılırsa)
CHUNK = 256 * 1024
NOTE_MAX, NOTE_CHARS = 6, 200
DOWNLOAD_DIR = "indirilen"           # <program>/guncelleme/indirilen
AUTO = "guncelleme.otomatik"

URLOPEN = urllib.request.urlopen      # (denemeler bunu kapatır: hiçbir deneme internete çıkmaz; bkz. testler/conftest.py)

_SHA = re.compile(r"^[0-9a-f]{64}$")
_FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]*\.zip$")


class FeedError(guncelle.UpdateError):
    """Bildirim okunamadı ya da geçersiz; indirilen dosya tutmadı. Yazısı kullanıcıya gösterilir."""


@dataclass
class Release:
    """Bildirim dosyasındaki sürüm."""
    version: str
    url: str
    size: int
    sha256: str
    notes: list[str] = field(default_factory=list)

    @property
    def file_name(self) -> str:
        return self.url.rsplit("/", 1)[-1]


def enabled(feed=None) -> bool:
    return bool(edition.FEED if feed is None else feed)


def _notes(raw) -> list[str]:
    if isinstance(raw, dict):                         # {"tr": [...], "en": [...]}: Türkçesi
        raw = raw.get("tr")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            text = " ".join(item.split())
            out.append(text if len(text) <= NOTE_CHARS else text[:NOTE_CHARS - 1].rstrip() + "…")
    return out[:NOTE_MAX]


def allowed_url(url, prefixes=None) -> bool:
    """Zip bu adresten indirilebilir mi: https, bilinen iki yerden biri, araya başka klasör ya da '..' girmemiş,
    adı düz bir .zip adı (yolun geri kalanında yalnızca sürüm etiketi gibi düz adlar)."""
    if not isinstance(url, str):
        return False
    for prefix in (edition.download_prefixes() if prefixes is None else prefixes):
        if prefix.startswith("https://") and url.startswith(prefix):
            parts = url[len(prefix):].split("/")
            return (1 <= len(parts) <= 2 and bool(_FILE.match(parts[-1]))
                    and all(re.match(r"^[A-Za-z0-9][A-Za-z0-9._\-]*$", p) for p in parts))
    return False


def parse(text, prefixes=None) -> Release:
    """Bildirim dosyasının yazısından sürüm bilgisi. Geçersizse FeedError (nedeni günlüğe; kullanıcıya kısa yazı)."""
    try:
        data = json.loads(text if isinstance(text, str) else bytes(text).decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise FeedError("Güncelleme bildirimi okunamadı (dosya bozuk).") from exc
    if not isinstance(data, dict):
        raise FeedError("Güncelleme bildirimi okunamadı (beklenen biçimde değil).")
    version, url, size, sha = data.get("version"), data.get("url"), data.get("size"), data.get("sha256")
    try:
        guncelle.version_key(version if isinstance(version, str) else "")
    except ValueError:
        raise FeedError("Güncelleme bildirimindeki sürüm adı tanınmadı.") from None
    if not allowed_url(url, prefixes):
        raise FeedError("Güncelleme bildirimindeki indirme adresi beklenen yerde değil; indirilmedi.")
    if isinstance(size, bool) or not isinstance(size, int) or not 0 < size <= ZIP_MAX:
        raise FeedError("Güncelleme bildirimindeki dosya boyutu geçersiz.")
    if not isinstance(sha, str) or not _SHA.match(sha.strip().lower()):
        raise FeedError("Güncelleme bildirimindeki özet (SHA-256) geçersiz.")
    return Release(version.strip(), url, size, sha.strip().lower(), _notes(data.get("notes")))


def _open(url: str, timeout: float, opener=None):
    from . import __version__
    req = urllib.request.Request(url, headers={"User-Agent": f"{edition.NAME}/{__version__}", "Accept": "*/*",
                                               "Cache-Control": "no-cache"})
    return (URLOPEN if opener is None else opener)(req, timeout=timeout)


def read_feed(feed=None, opener=None) -> str:
    """Bildirim dosyasının yazısı. Bağlanılamazsa ya da dosya çok büyükse FeedError."""
    url = edition.FEED if feed is None else feed
    if not url or not str(url).startswith("https://"):
        raise FeedError("Güncelleme adresi tanımlı değil.")
    try:
        with _open(str(url), FEED_TIMEOUT_S, opener) as resp:
            raw = resp.read(FEED_MAX + 1)
    except Exception as exc:  # noqa: BLE001 — internet yok, zaman aşımı…
        if getattr(exc, "code", None) == 404:          # (urllib.error.HTTPError) dosya yok: henüz yayımlanmadı
            raise FeedError("Yayımlanmış bir sürüm bulunamadı (programın GitHub sayfası henüz açılmamış olabilir).") \
                from exc
        raise FeedError(f"Güncelleme denetlenemedi: internete ya da GitHub'a bağlanılamadı ({type(exc).__name__}).") \
            from exc
    if len(raw) > FEED_MAX:
        raise FeedError("Güncelleme bildirimi beklenenden büyük; okunmadı.")
    try:
        return raw.decode("utf-8")
    except UnicodeError as exc:
        raise FeedError("Güncelleme bildirimi okunamadı (dosya bozuk).") from exc


def latest(feed=None, opener=None, prefixes=None) -> Release:
    """Yayındaki son sürüm (kuruludan eski de olabilir). Bakılamadıysa ya da bildirim geçersizse FeedError."""
    return parse(read_feed(feed, opener), prefixes)


def newer(release: Release, current: str) -> bool:
    """Yayındaki sürüm kuruludan YENİ mi? (Aynısı ya da eskisi önerilmez: daha yeni bir paket kullanan geri çekilmez.)"""
    return guncelle.relation(release.version, current) == "yeni"


def check(current: str, feed=None, opener=None, prefixes=None) -> Release | None:
    """Yayındaki sürüm kuruludan yeniyse onu, değilse None döndürür. Bakılamadıysa FeedError."""
    release = latest(feed, opener, prefixes)
    return release if newer(release, current) else None


def describe(release: Release, current: str) -> str:
    lines = [f"Yeni sürüm var: {release.version} (kurulu: {current}; {release.size / 1_048_576:.0f} MB)."]
    lines += ["  • " + note for note in release.notes]
    return "\n".join(lines)


def download_dir(app_dir) -> Path:
    return Path(app_dir) / guncelle.STAGE_DIR / DOWNLOAD_DIR


def clear_downloads(app_dir) -> None:
    """İndirilmiş (ve artık gerekmeyen) zip'leri siler; klasör boşaldıysa onu da."""
    folder = download_dir(app_dir)
    try:
        for item in folder.iterdir():
            if item.is_file():
                item.unlink()
        folder.rmdir()
        folder.parent.rmdir()
    except OSError:
        pass


def download(release: Release, app_dir, opener=None, progress=None, cancelled=None, prefixes=None) -> Path:
    """Zip'i indirir, boyutunu ve özetini denetler; dosyanın yolunu döndürür. Tutmazsa dosya silinir, FeedError.
    progress(inen bayt, toplam): ilerleme. cancelled(): True dönerse indirme bırakılır (FeedError)."""
    if not allowed_url(release.url, prefixes) or not 0 < release.size <= ZIP_MAX or not _SHA.match(release.sha256):
        raise FeedError("İndirme adresi beklenen yerde değil; indirilmedi.")
    folder = download_dir(app_dir)
    clear_downloads(app_dir)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / release.file_name
    part = folder / (release.file_name + ".part")
    digest, got = hashlib.sha256(), 0
    try:
        with _open(release.url, ZIP_TIMEOUT_S, opener) as resp, open(part, "wb") as out:
            while True:
                if cancelled is not None and cancelled():
                    raise FeedError("İndirme bırakıldı.")
                chunk = resp.read(CHUNK)
                if not chunk:
                    break
                got += len(chunk)
                if got > release.size:
                    raise FeedError("İnen dosya bildirilenden büyük; kurulmadı.")
                digest.update(chunk)
                out.write(chunk)
                if progress is not None:
                    progress(got, release.size)
        if got != release.size:
            raise FeedError("İndirme yarıda kaldı (dosya eksik indi). İnternetinizi denetleyip yeniden deneyin.")
        if digest.hexdigest() != release.sha256:
            raise FeedError("İnen dosya yayımlananla aynı değil (özeti tutmuyor); kurulmadı. Yeni sürüm az önce "
                            "çıktıysa birkaç dakika sonra yeniden deneyin.")
        os.replace(part, target)
    except FeedError:
        _forget(part)
        raise
    except Exception as exc:  # noqa: BLE001 — bağlantı koptu, diske yazılamadı…
        _forget(part)
        raise FeedError(f"Yeni sürüm indirilemedi ({type(exc).__name__}). İnternetinizi denetleyip yeniden deneyin.") \
            from exc
    return target


def _forget(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def automatic(cfg, feed=None) -> bool:
    """Açılışta kendiliğinden denetlensin mi: adres tanımlı ve seçenek açık."""
    return enabled(feed) and cfg.get(AUTO, True) is not False
