"""Oyun arayüzündeki kısa İngilizce yazılar (düğmeler, menü başlıkları) için küçük bir İngilizce → Türkçe sözlük.

Makine çevirisi tek sözcüklü düğmeleri bağlamsız çevirir. Örnek: Google "Buy" için "Satın almak",
"Sell" için "Satmak", "RMB Inspect" için "RMB İncelemesi", "SPC Sell" için "SPC Satışı" verdi; bilgisayardaki model
"CONFIRM" için "İTİRAF ET", "Exit Application" için "Çıkış Başvurusu", "Grenade" için "Grenaat" der. Bu yazılar burada
düğmenin üstünde olması gerektiği gibi (emir kipi: "Satın al", "İncele") ve internete gitmeden, anında çevrilir.

Yalnızca yazının TAMAMI sözlükteki bir girdiyse kullanılır (cümlenin içindeki sözcüklere dokunulmaz). Yazının başındaki
tuş adı ("SPC Buy", "RMB Inspect", "Esc Back": oyunun tuş simgesi yazı gibi okunur) olduğu gibi bırakılır.
Yazının büyük/küçük harf düzeni korunur ("CONFIRM" → "ONAYLA")."""
from __future__ import annotations

import re

# Düğme ve menü yazıları. Anahtarlar küçük harfli; karşılıklar cümle düzeninde (ilk harf büyük).
_EN_TR = {
    # alışveriş, eşya
    "buy": "Satın al", "purchase": "Satın al", "sell": "Sat", "sell all": "Hepsini sat", "inspect": "İncele",
    "equip": "Kuşan", "unequip": "Çıkar", "upgrade": "Yükselt", "craft": "Üret", "repair": "Onar",
    "trade": "Takas", "use": "Kullan", "drop": "Bırak", "discard": "At", "take": "Al", "take all": "Hepsini al",
    "pick up": "Al", "compare": "Karşılaştır", "sort": "Sırala", "details": "Ayrıntılar",
    # onay
    "confirm": "Onayla", "cancel": "İptal", "accept": "Kabul et", "decline": "Reddet", "apply": "Uygula",
    "yes": "Evet", "no": "Hayır", "ok": "Tamam", "okay": "Tamam",
    # gezinme
    "back": "Geri", "next": "Sonraki", "previous": "Önceki", "continue": "Devam et", "resume": "Devam et",
    "skip": "Geç", "close": "Kapat", "select": "Seç", "exit": "Çıkış", "quit": "Çıkış", "leave": "Ayrıl",
    "retry": "Yeniden dene", "restart": "Yeniden başlat", "pause": "Duraklat", "start": "Başla",
    "search": "Ara", "filter": "Filtrele", "reset": "Sıfırla", "delete": "Sil", "remove": "Kaldır",
    "save": "Kaydet", "load": "Yükle", "create": "Oluştur", "join": "Katıl", "ready": "Hazır",
    "interact": "Etkileşim", "talk": "Konuş", "respawn": "Yeniden doğ", "deploy": "Konuşlan",
    # menü
    "new game": "Yeni oyun", "load game": "Oyun yükle", "save game": "Oyunu kaydet", "main menu": "Ana menü",
    "options": "Seçenekler", "settings": "Ayarlar", "controls": "Kontroller", "gameplay": "Oynanış",
    "graphics": "Grafikler", "audio": "Ses", "video": "Görüntü", "language": "Dil", "difficulty": "Zorluk",
    "credits": "Emeği geçenler", "help": "Yardım", "tutorial": "Öğretici",
    "quit game": "Oyundan çık", "exit game": "Oyundan çık", "exit application": "Uygulamadan çık",
    "quit to desktop": "Masaüstüne çık", "exit to desktop": "Masaüstüne çık",
    "exit to main menu": "Ana menüye dön", "return to main menu": "Ana menüye dön",
    "quit to main menu": "Ana menüye dön",
    "loading": "Yükleniyor", "loading...": "Yükleniyor...", "saving": "Kaydediliyor", "saving...": "Kaydediliyor...",
    "game over": "Oyun bitti", "victory": "Zafer", "defeat": "Yenilgi", "on": "Açık", "off": "Kapalı",
    # sık geçen eşya ve bölüm adları
    "inventory": "Envanter", "equipment": "Ekipman", "character": "Karakter", "map": "Harita",
    "quest": "Görev", "quests": "Görevler", "skill": "Yetenek", "skills": "Yetenekler",
    "item": "Eşya", "items": "Eşyalar", "weapon": "Silah", "weapons": "Silahlar", "armor": "Zırh",
    "ammo": "Cephane", "grenade": "El bombası", "consumable": "Sarf malzemesi", "consumables": "Sarf malzemeleri",
    "damage": "Hasar", "health": "Can", "stamina": "Dayanıklılık", "level": "Seviye",
}

# Yazının başında durabilen tuş adları (oyunun tuş simgesi yazı gibi okunur). Tek harfli tuşlardan "A" ve "I"
# alınmaz: İngilizcede sözcüktürler ("A Quest", "I agree").
_KEYS = frozenset(
    ["spc", "space", "rmb", "lmb", "mmb", "esc", "tab", "enter", "shift", "ctrl", "alt", "del", "backspace", "ins",
     "home", "end", "pgup", "pgdn", "lt", "rt", "lb", "rb", "ls", "rs"]
    + [f"f{n}" for n in range(1, 13)] + [ch for ch in "bcdefghjklmnopqrstuvwxyz0123456789"])

_SPACES = re.compile(r"\s+")


def _tr_upper(text: str) -> str:
    return text.replace("i", "İ").replace("ı", "I").upper()


def _tr_lower(text: str) -> str:
    return text.replace("İ", "i").replace("I", "ı").lower()


def _shape(source: str, translation: str) -> str:
    """Çeviriyi kaynağın harf düzenine sokar: TAMAMI BÜYÜK → TAMAMI BÜYÜK, tamamı küçük → tamamı küçük, Her Sözcük
    Büyük → Her Sözcük Büyük; ötekiler cümle düzeninde (yalnız ilk harf büyük)."""
    letters = [ch for ch in source if ch.isalpha()]
    if not letters:
        return translation
    if len(letters) >= 2 and all(ch.isupper() for ch in letters):
        return _tr_upper(translation)
    if all(ch.islower() for ch in letters):
        return _tr_lower(translation)
    words = [w for w in source.split() if w[:1].isalpha()]
    if len(words) >= 2 and all(w[:1].isupper() for w in words):
        return " ".join(_tr_upper(w[:1]) + w[1:] for w in translation.split())
    return translation


def lookup(text: str, target: str, source: str = "auto", default_source: str = "en") -> str | None:
    """Yazının tamamı sözlükteyse çevirisi, değilse None. Yalnızca İngilizceden Türkçeye; kaynak dil "auto" ise
    varsayılan kaynak dile (ekran okuma dili) bakılır."""
    if (target or "").split("-")[0].lower() != "tr":
        return None
    src = (source or "auto").split("-")[0].lower()
    if src == "auto":
        src = (default_source or "en").split("-")[0].lower()
    if src != "en":
        return None
    clean = _SPACES.sub(" ", text or "").strip()
    if not clean or len(clean) > 40:
        return None
    hit = _EN_TR.get(clean.lower())
    if hit is not None:
        return _shape(clean, hit)
    key, _, rest = clean.partition(" ")
    if rest and key.lower() in _KEYS and (len(key) > 1 or key.isupper() or key.isdigit()):
        hit = _EN_TR.get(rest.lower())
        if hit is not None:
            return f"{key} {_shape(rest, hit)}"
    return None
