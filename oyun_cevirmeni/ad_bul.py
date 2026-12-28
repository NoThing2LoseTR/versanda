"""Oyunun uydurma adlarını program kendisi bulur.

Amaç: program oyunları tanısın ve çevrilmeyecek adları (karakter, yer adları) sözlüğe kendisi eklesin.
Oyun sözlüğü (oyun_sozlugu.py) adları korur ama adı birinin yazması gerekir:
"Mudtooth" listede yokken "Mudtooth's Tonic" → "Çamurdiş Toniği" oldu.

NE BULUNUR: İngilizce bir cümlenin ORTASINDA büyük harfle başlayan, İngilizce sözcük listesinde olmayan sözcük
("Mudtooth", "Yaesha", "Brabus", "Nimue"). Cümle başındaki sözcük sayılmaz (her sözcük orada büyük harfle başlar).

NE BULUNAMAZ (bilerek): gündelik bir sözcük olan adlar ("Whispers", "Cass", "Rigs", "Dwell") ve büyük harfle yazılan
terimler ("Relic", "Traveler"): bunlar sözcük listesindedir, addan ayırt edilemez; sözlüğe elle yazılır.

YANLIŞ OKUMAYA VE TERİME KARŞI ÖNLEMLER (emin olunamayan eklenmez):
  - en az NEED ayrı yerde görülmeli. "Ayrı yer" sözcüğün SOLUNDAKİ üç sözcüğe göre ayırt edilir: harf harf
    beliren altyazı uzadıkça yeniden okunur ("Well, Mudtooth" → "Well, Mudtooth told me"); solu değişmediği için
    bir kez sayılır;
  - en az MIN_LEN harf; yalnızca harf; "Xxxx" biçimi (tamamı büyük ya da içinde büyük harf olan sayılmaz);
  - bilinen bir İngilizce sözcüğe (ya da okuyucunun sık karıştırdığı bir harf çiftiyle ona) bir harf uzak olmamalı
    ("Trayeler" ← "Traveler"); bilinen bir sözcüğün ekli/önekli biçimi olmamalı ("Reforged", "Huntress");
  - önünde tanımlık (the, a, your, this …) olan sözcük terimdir ("the Huntress", "a Simulacrum"): öyle görülmeler
    ad görülmelerinin üçte birini geçerse ad sayılmaz; aynı sözcük cümle ortasında küçük harfle de geçiyorsa yine;
  - yazı cümle gibi olmalı: içinde en az iki İngilizce işlev sözcüğü, sözcüklerinin çoğu küçük harfle (başlık değil).

Bulunanlar OYUNA GÖRE tutulur (oyun = canlı çevirinin izlediği program; bkz. onde.FrontGuard) ve program klasöründeki
bulunan_adlar.json dosyasına yazılır. Dosyada cümleler YOKTUR: yalnızca sözcükler, sayıları ve cümlelerin kısa
özetleri (aynı cümle iki kez sayılmasın diye). Kullanıcı sözlük penceresinden bir adı tek tıkla kapatabilir."""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import zlib

log = logging.getLogger("oyun_cevirmeni.ad_bul")

FILE = "bulunan_adlar.json"
NEED = 3                 # bu kadar ayrı cümlede görülen aday addır
MIN_LEN = 4
RATIO = 3                # ad görülmeleri, tanımlıklı (ve küçük harfli) görülmelerin en az bu kadar katı olmalı
KEEP_HASHES = 12         # aday başına saklanan cümle özeti (aynı cümle yeniden sayılmasın)
MAX_WORDS = 600          # oyun başına tutulan sözcük (dolunca en eski doğrulanmamış adaylar atılır)
MAX_TEXT = 400           # bundan uzun yazıya bakılmaz
SAVE_EVERY_S = 60.0      # bekleyen adaylar en çok bu sıklıkta dosyaya yazılır (yeni ad hemen yazılır)
UNKNOWN_GAME = "genel"   # izlenen program bilinmiyorsa

# Yalnızca tanımlık olabilenler: "that" bağlaç ("I heard that Brabus…"), "her" tümleç ("tell her Mudtooth sent you")
# da olabildiği için sayılmaz
DETERMINERS = frozenset((
    "the", "a", "an", "this", "these", "those", "my", "your", "its", "our", "their", "some", "any", "each", "every",
    "another"))
FUNCTION = frozenset((
    "the", "a", "an", "and", "to", "of", "in", "is", "it", "you", "i", "my", "your", "that", "this", "for", "on",
    "with", "be", "have", "had", "as", "at", "are", "was", "but", "not", "what", "me", "we", "can", "do", "he", "she",
    "they", "his", "her", "there", "here", "from", "if", "so", "will", "would", "could", "should", "has", "been",
    "were", "about", "just", "know", "who", "when", "where", "how", "by", "or", "them", "him", "us", "all", "one"))
_SUFFIXES = ("'s", "s", "es", "ed", "d", "ing", "er", "ers", "or", "ors", "est", "ly", "ness", "less", "ful", "ress",
             "ist", "ists", "ism", "ity", "able", "ish", "like", "man", "men", "ling", "lings", "y", "ies", "ian",
             "ians", "ic", "al", "ous", "ment", "ship", "hood", "ward", "wards")
_PREFIXES = ("re", "un", "non", "pre", "mis", "over", "out", "sub", "anti", "semi", "super", "under", "fore", "dis")
_CONFUSIONS = (("rn", "m"), ("m", "rn"), ("vv", "w"), ("cl", "d"), ("ii", "u"), ("li", "h"), ("l", "i"), ("i", "l"))
_TOKEN = re.compile(r"[A-Za-z]+(?:['’][A-Za-z]+)*")
_NAME = re.compile(r"[A-Z][a-z]{%d,}" % (MIN_LEN - 1))
_LOWER = re.compile(r"[a-z]{%d,}" % MIN_LEN)
_LETTERS = "abcdefghijklmnopqrstuvwxyz"


def game_key(exe: str) -> str:
    """Programın adı ("Remnant2-Win64-Shipping.exe") → oyunun anahtarı ("remnant2-win64-shipping")."""
    name = str(exe or "").replace("/", "\\").rsplit("\\", 1)[-1].strip().lower()
    if name.endswith(".exe"):
        name = name[:-4]
    return name or UNKNOWN_GAME


def game_title(exe: str) -> str:
    """Pencerede görünen ad: programın adı, uzantısız ve sık görülen ekleri olmadan."""
    name = str(exe or "").replace("/", "\\").rsplit("\\", 1)[-1].strip()
    if name.lower().endswith(".exe"):
        name = name[:-4]
    name = re.sub(r"(?i)[-_ ]?(win64|win32|x64|x86)?[-_ ]?shipping$", "", name)
    return name or "oyun bilinmiyor"


def _edits1(word: str):
    """Sözcüğe bir harf uzak bütün yazılışlar (silme, değiştirme, ekleme, yer değiştirme)."""
    for i in range(len(word) + 1):
        left, right = word[:i], word[i:]
        if right:
            yield left + right[1:]
            if len(right) > 1:
                yield left + right[1] + right[0] + right[2:]
            for ch in _LETTERS:
                yield left + ch + right[1:]
        for ch in _LETTERS:
            yield left + ch + right


def english_like(word: str, known) -> bool:
    """Sözcük (küçük harfle) İngilizce mi, ya da İngilizce bir sözcüğün ekli biçimi, yanlış okunuşu olabilir mi?"""
    w = word.lower()
    if w in known:
        return True
    for suffix in _SUFFIXES:
        if w.endswith(suffix) and len(w) - len(suffix) >= 3:
            stem = w[:-len(suffix)]
            if stem in known or stem + "e" in known or (len(stem) > 3 and stem[-1] == stem[-2] and stem[:-1] in known):
                return True
            if suffix in ("ies", "ian", "ians") and stem + "y" in known:
                return True
    for prefix in _PREFIXES:
        if w.startswith(prefix) and len(w) - len(prefix) >= 3 and w[len(prefix):] in known:
            return True
    for wrong, right in _CONFUSIONS:                 # okuyucunun karıştırdığı harf çiftleri ("Rernnant")
        at = w.find(wrong)
        while at >= 0:
            if w[:at] + right + w[at + len(wrong):] in known:
                return True
            at = w.find(wrong, at + 1)
    return any(cand in known for cand in _edits1(w))


def scan(text: str) -> tuple[list[tuple[str, str, str]], bool]:
    """Yazıdaki sözcükler: ([(sözcük, tür, solundaki üç sözcük)], yazı cümle gibi mi). Tür: "ad" (cümle ortasında
    "Xxxx", önünde tanımlık yok), "tanimlik" (önünde tanımlık var), "kucuk" (cümle ortasında tamamı küçük harfli),
    "" (ötekiler)."""
    out: list[tuple[str, str, str]] = []
    start, prev_end, prev_low = True, 0, ""
    capitals = lowers = 0
    function: set[str] = set()
    before: list[str] = []
    for m in _TOKEN.finditer(text or ""):
        tok = m.group(0)
        gap = text[prev_end:m.start()]
        if prev_end and gap.strip(" ,") != "":
            start = True                             # arada nokta, tırnak, tire, satır sonu: yeni cümle sayılır
        low = tok.lower()
        word = tok[:-2] if low.endswith(("'s", "’s")) else tok
        kind = ""
        if low in FUNCTION:
            function.add(low)
        if not start:
            if word[:1].isupper():
                capitals += 1
            else:
                lowers += 1
            if _NAME.fullmatch(word):
                kind = "tanimlik" if (prev_low in DETERMINERS and gap == " ") else "ad"
            elif _LOWER.fullmatch(word):
                kind = "kucuk"
        out.append((word, kind, " ".join(before[-3:])))
        before.append(low)
        start, prev_end, prev_low = False, m.end(), low
    sentence = len(out) >= 4 and len(function) >= 2 and lowers >= 2 and lowers >= capitals * 1.5
    return out, sentence


def digest(left: str) -> str:
    """Sözcüğün solundaki sözcüklerin kısa özeti (aynı yer yeniden okununca bir daha sayılmasın). Sözcüklerin
    kendisi saklanmaz."""
    return f"{zlib.crc32((left or '').encode('utf-8')) & 0xFFFFFFFF:08x}"


class NameFinder:
    """known: bilinen İngilizce sözcükler (küçük harfle; None ise sozcukler.load()). path: bulunan_adlar.json."""

    def __init__(self, path, known=None, clock=time.monotonic):
        self.path = str(path) if path else None
        self._known = known
        self.clock = clock
        self._lock = threading.Lock()
        self._games: dict[str, dict] = {}
        self._verdicts: dict[str, bool] = {}         # sözcük → İngilizceye benziyor mu (bir kez hesaplanır)
        self._dirty = False
        self._saved_t = clock()
        self.version = 0                             # kullanılan adlar değiştikçe artar (sözlük yeniden kurulsun)
        self.load()

    # --- dosya -------------------------------------------------------------------------------------------------------
    def load(self) -> None:
        games: dict[str, dict] = {}
        if self.path:
            try:
                with open(self.path, encoding="utf-8") as f:
                    data = json.load(f)
                for key, raw in (data.get("oyunlar") or {}).items():
                    words = {}
                    for word, rec in (raw.get("sozcukler") or {}).items():
                        if isinstance(word, str) and _NAME.fullmatch(word) and isinstance(rec, dict):
                            words[word] = {"n": int(rec.get("n", 0)), "d": int(rec.get("d", 0)),
                                           "k": int(rec.get("k", 0)),
                                           "h": [str(h) for h in (rec.get("h") or [])][-KEEP_HASHES:]}
                    games[str(key)] = {"ad": str(raw.get("ad") or ""), "sozcukler": words,
                                       "kapali": {str(w) for w in (raw.get("kapali") or [])}}
            except FileNotFoundError:
                pass
            except Exception:  # noqa: BLE001 — bozuk dosya: baştan başlanır (adlar yeniden bulunur)
                log.warning("Bulunan adlar okunamadı; baştan başlanıyor", exc_info=True)
                games = {}
        with self._lock:
            self._games = games
            self.version += 1

    def flush(self, force: bool = False) -> bool:
        """Değişiklik varsa dosyaya yazar (force değilse en çok SAVE_EVERY_S'de bir). Yazıldıysa True."""
        if not self.path:
            return False
        with self._lock:
            if not self._dirty or (not force and self.clock() - self._saved_t < SAVE_EVERY_S):
                return False
            data = {"surum": 1, "oyunlar": {
                key: {"ad": g["ad"], "kapali": sorted(g["kapali"]),
                      "sozcukler": {w: dict(rec, h=list(rec["h"])) for w, rec in g["sozcukler"].items()}}
                for key, g in self._games.items()}}
            self._dirty = False
            self._saved_t = self.clock()
        try:
            tmp = self.path + ".yeni"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
            return True
        except OSError:
            log.warning("Bulunan adlar yazılamadı", exc_info=True)
            return False

    # --- bulma -------------------------------------------------------------------------------------------------------
    def _known_words(self):
        if self._known is None:
            from . import sozcukler
            self._known = sozcukler.load()
        return self._known

    def _english_like(self, word: str) -> bool:
        verdict = self._verdicts.get(word)
        if verdict is None:
            if len(self._verdicts) > 5000:
                self._verdicts.clear()
            verdict = self._verdicts[word] = english_like(word, self._known_words())
        return verdict

    @staticmethod
    def _is_name(rec: dict) -> bool:
        return rec["n"] >= NEED and rec["n"] >= RATIO * rec["d"] and rec["n"] >= RATIO * rec["k"]

    def observe(self, game: str, text: str, skip=frozenset(), exe: str = "") -> int:
        """Bir yazıya bakar (çeviriye giden, temiz okunmuş yazı). skip: sözlükte zaten olan sözcükler (küçük harfle).
        Dönüş: bu yazıyla ad olduğu kesinleşen sözcük sayısı."""
        if not text or len(text) > MAX_TEXT or not self._known_words():
            return 0
        tokens, sentence = scan(text)
        if not sentence:
            return 0
        key = game or UNKNOWN_GAME
        new = 0
        with self._lock:
            g = self._games.get(key)
            words = g["sozcukler"] if g else {}
            seen: set[str] = set()
            for word, kind, left in tokens:
                if not kind:
                    continue
                stamp = digest(left)
                if kind == "kucuk":
                    word = word.capitalize()
                    rec = words.get(word)
                    field = "k"
                else:
                    if word.lower() in skip or self._english_like(word):
                        continue
                    rec = words.get(word)
                    field = "n" if kind == "ad" else "d"
                    if rec is None:
                        if g is None:
                            g = self._games[key] = {"ad": game_title(exe), "sozcukler": {}, "kapali": set()}
                            words = g["sozcukler"]
                        rec = words[word] = {"n": 0, "d": 0, "k": 0, "h": []}
                if rec is None or (word, field) in seen or stamp + field in rec["h"]:
                    continue
                seen.add((word, field))
                was = self._is_name(rec)
                rec[field] += 1
                rec["h"] = (rec["h"] + [stamp + field])[-KEEP_HASHES:]
                self._dirty = True
                now = self._is_name(rec)
                if now != was:
                    self.version += 1
                    if now:
                        new += 1
            if g is not None:
                if exe and not g["ad"]:
                    g["ad"] = game_title(exe)
                if len(words) > MAX_WORDS:
                    for word in [w for w, rec in words.items() if not self._is_name(rec)][:len(words) - MAX_WORDS]:
                        del words[word]
        if new:
            log.info("Oyun adları: %d yeni ad bulundu (bu oyunda kullanılan %d ad)", new, len(self.names(key)))
            self.flush(force=True)
        return new

    # --- kullanım ----------------------------------------------------------------------------------------------------
    def names(self, game: str) -> list[str]:
        """Bu oyunda bulunan ve kapatılmamış adlar."""
        with self._lock:
            g = self._games.get(game or UNKNOWN_GAME)
            if not g:
                return []
            return sorted(w for w, rec in g["sozcukler"].items() if self._is_name(rec) and w not in g["kapali"])

    def listing(self) -> list[tuple[str, str, list[tuple[str, bool]]]]:
        """Pencere için: [(oyun anahtarı, görünen ad, [(ad, kullanılıyor mu)])], adı bulunmuş oyunlar."""
        out = []
        with self._lock:
            for key, g in self._games.items():
                found = sorted(w for w, rec in g["sozcukler"].items() if self._is_name(rec))
                if found:
                    out.append((key, g["ad"] or game_title(key), [(w, w not in g["kapali"]) for w in found]))
        return sorted(out, key=lambda item: item[1].lower())

    def set_on(self, game: str, name: str, on: bool) -> bool:
        """Bulunan bir adı kapatır ya da yeniden açar. Değiştiyse True (hemen dosyaya yazılır)."""
        with self._lock:
            g = self._games.get(game or UNKNOWN_GAME)
            if not g or name not in g["sozcukler"] or (name not in g["kapali"]) == bool(on):
                return False
            if on:
                g["kapali"].discard(name)
            else:
                g["kapali"].add(name)
            self._dirty = True
            self.version += 1
        self.flush(force=True)
        return True
