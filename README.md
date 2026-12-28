# Versanda

Oyunlardaki yabancı yazıları (altyazı, diyalog, menü, eşya açıklaması) Türkçeye çevirip tam yazının üstünde gösteren
Windows programı. Oyunun dosyalarına dokunmaz, yalnızca ekranı okur; her oyunda çalışır.

> **Program yenidir:** her bilgisayarda ve her oyunda denenmedi. Sorun görürseniz [Issues](https://github.com/NoThing2LoseTR/versanda/issues) bölümünden bildirin.

## İndir

**[Versanda_v0.0.1.zip](https://github.com/NoThing2LoseTR/versanda/raw/indir/Versanda_v0.0.1.zip)** (sürüm 0.0.1, 14 MB; kurulumda ayrıca yaklaşık 1 GB iner)

## Kurulum

1. İndirdiğiniz zip'e sağ tıklayıp **Tümünü ayıkla** deyin.
2. Çıkan klasördeki `kur.bat` dosyasına çift tıklayın. Program imzalı değildir: Windows "bilinmeyen yayımcı" derse **Daha fazla bilgi**, sonra **Yine de çalıştır**.
3. Gerisini kendisi yapar: Python'u, paketleri ve ekran okuma dillerini kurar, programı `C:\Versanda` klasörüne koyar, masaüstüne ve Başlat menüsüne **Versanda** kısayolu ekler.

Gerekenler: Windows 10 ya da 11 ve internet bağlantısı.

## Kullanım

| Kısayol | Ne yapar |
| --- | --- |
| Alt + V | Canlı çeviri: ekranı sürekli izler, her yazının üstüne çevirisini koyar |
| Alt + C | Ekrandaki yazıları bir kez çevirir |
| Alt + F5 | Yalnız seçtiğiniz alanı izler |

Ayrıntılı kılavuz: [`BENIOKU_ceviri.txt`](BENIOKU_ceviri.txt) (zip'in içinde `BENIOKU.txt`). Sürümden sürüme ne değişti: [`GECMIS.txt`](GECMIS.txt).

## Nasıl çalışır

- Ekrandaki yazıyı Windows'un kendi okuyucusu ve iki küçük model, bilgisayarınızda okur.
- Çeviri: önce Google; yavaşsa ya da sınır koyarsa Microsoft; internet yoksa bilgisayardaki model (Meta NLLB-200).
- Oyun sözlüğü: oyunun kendi adları çevrilmez, terimleri hep aynı çevrilir.
- Güncelleme: program her açılışta bu depodaki `guncelleme.json` dosyasına bakar ve haber verir. Siz istemeden indirmez, kurmaz.

## Gizlilik

Çevrim içi kipte ekranda okunan **yazılar** çevrilmek üzere Google'ın, gerektiğinde Microsoft'un çeviri adresine gönderilir; ekran görüntüsü gönderilmez. Çevrim dışı kipte hiçbir yazı bilgisayarınızdan çıkmaz. Program başka hiçbir yere bilgi göndermez; hesap, kayıt, reklam yoktur.

## Kaynak kodu

| Yer | Ne |
| --- | --- |
| `oyun_cevirmeni/` | Programın kendisi (Python, PySide6) |
| `oyun_cevirmeni/veri/` | Okuma modelleri, İngilizce sözcük listesi, hazır oyun sözlüğü, simge, lisans notları |
| `Versanda.bat` | Programı açan dosya |
| `guncelleme.json` | Programın baktığı "son sürüm" bildirimi |

İndirilecek zip bu deponun `indir` dalındadır; kurulum dosyası (`kur.bat`) ve paket listesi onun içindedir.

## Lisans

Versanda'nın kodu [MIT lisanslıdır](LICENSE). Pakette gelen okuma modelleri ve sonradan indirilen çeviri modeli kendi lisanslarını taşır: [`oyun_cevirmeni/veri/LISANS.txt`](oyun_cevirmeni/veri/LISANS.txt).
