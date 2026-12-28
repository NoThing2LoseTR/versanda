"""Programın adları ve ayar dosyasındaki damgası.

Program yalnızca ekrandaki yazıları çevirir. İlk adı Oyun Çevirmeni'ydi: Python paketinin, günlük dosyasının ve
ortak model klasörünün adında o ad durur (aşağıda).
"""
from __future__ import annotations

# Programın adı VERSANDA (ilk adı Oyun Çevirmeni'ydi).
# Latince "versare"den: "çevrilecek olanlar". Değişen: pencerelerin başlığı, kılavuz, zip'in ve kurulum klasörünün adı
# (C:\Versanda), masaüstü kısayolu. DEĞİŞMEYEN (bilerek): Python paketinin adı (oyun_cevirmeni), günlük dosyasının
# adı, tek kopya kilidi (eski adlı sürümle aynı anda açılmasın), ortak model klasörü (ProgramData\OyunCevirmeni:
# 650 MB'lık model yeniden inmesin).
NAME = "Versanda"
UPPER_NAME = "VERSANDA"
OLD_NAME = "Oyun Çevirmeni"           # ilk ad (eski kurulumlar, eski kısayol, eski zip'ler)
FOLDER = "Versanda"                   # kurulum klasörünün ve zip'in içindeki klasörün adı
OLD_FOLDER = "OyunCevirmeni"          # ... eski adı (bkz. guncelle.TOPS, kurulum.borrow)
ICON_FILE = "versanda.ico"            # oyun_cevirmeni/veri içinde (pencere simgesi ve masaüstü kısayolu)
LOG_NAME = "oyun_cevirmeni.log"       # günlük dosyasının adı (ilk addan kalma)
STAMP = "ceviri"                      # ayarlar.json > "surum": dosyayı en son hangi program yazdı (config.migrate)

# Yeni sürümün denetlendiği yer (bkz. guncelle_ag.py): programın GitHub deposu. Kaynak ve bu bildirim dosyası main
# dalında, indirme dosyası indir dalındadır.
# İkisi de None yapılırsa program internete hiç bakmaz, Ayarlar'daki "Güncellemeyi denetle" düğmesi
# de görünmez. Bildirim dosyası yokken kendiliğinden denetleme sessiz kalır, düğme "yayımlanmış sürüm bulunamadı" der.
REPO_PAGE = "https://github.com/NoThing2LoseTR/versanda"
FEED = "https://raw.githubusercontent.com/NoThing2LoseTR/versanda/main/guncelleme.json"
DOWNLOAD_PLACES = ("/raw/indir/", "/releases/download/")     # zip yalnızca deponun bu iki yerinden inebilir


def download_prefixes(page=None) -> tuple:
    page = REPO_PAGE if page is None else page
    return tuple(str(page).rstrip("/") + place for place in DOWNLOAD_PLACES) if page else ()
