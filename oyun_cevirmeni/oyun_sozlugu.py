"""Oyun sözlüğü: oyuna özgü adlar çevrilmez, terimler hep aynı karşılıkla çevrilir.

Makine çevirisi oyunun kendi adlarını ve terimlerini bilmez. Örnek (Remnant 2): karakterin
adı "Mudtooth" bir yerde olduğu gibi kaldı, "Mudtooth's Tonic" ise "Çamurdiş Toniği" oldu; "Ward 13" → "Koğuş 13";
"Relic" bir yazıda "Kalıntı", ötekinde "Yadigar"; "Iron" (demir) → "Ütü"; "Concoction" → çevrim içi "Karışım",
çevrim dışı "Yapıştırmalık".

Sözlük düz bir metin dosyasıdır; her satır bir girdidir:

    Mudtooth                      çevrilmeyecek ad (olduğu gibi kalır)
    Relic = Kalıntı               sabit karşılık (yazının tamamı buysa doğrudan; cümlenin içindeyse düzeltilir)
    Relic = Kalıntı | Yadigar     "|" işaretinden sonrası: çeviride görülürse düzeltilecek yanlış karşılıklar
    !Ward 13                      (yalnızca kullanıcının dosyasında) programla gelen bu girdi KULLANILMAZ
    # ...                         açıklama satırı

Programla birlikte gelen liste (veri/oyun_sozlugu.txt) her sürümde yenilenir; kullanıcının kendi eklediği satırlar
program klasöründeki oyun_sozlugu.txt dosyasında durur (güncelleme ona dokunmaz) ve aynı girdide önce gelir.
Kullanıcı o dosyayı elle değil, programın içindeki sözlük penceresinden düzenler (bkz. sozluk_penceresi.py; UserFile
dosyayı satır satır okur, açıklamalara ve tanımadığı satırlara dokunmadan girdileri ekler, değiştirir, siler).

NASIL ÇALIŞIR (çeviriye hiçbir işaret eklenmez; çeviri yapıldıktan SONRA bakılır):
 - Yazının tamamı bir girdiyse çeviri hizmetine hiç gidilmez.
 - Cümlede bir ad geçiyorsa ve çeviride o ad yoksa, hizmet onu çevirmiştir. Hizmetin o adı tek başına nasıl çevirdiği
   öğrenilir ("Mudtooth" → "Çamurdiş") ve çevirideki o sözcük adla değiştirilir (eki ada göre yenilenir:
   "Çamurdiş'in" → "Mudtooth'un"). Ad, yazıda listedeki gibi (büyük harfle başlayarak) ya da TAMAMI BÜYÜK
   geçiyorsa addır: "Whispers" bir kişidir, "aberrant whispers" değildir.
 - Cümlede bir terim geçiyorsa ve çeviride sabit karşılığı yoksa, hizmetin o terim için verdiği karşılık (öğrenilen
   ya da "|" ile yazılan) sabit karşılıkla değiştirilir; Türkçe eki yeni sözcüğe göre YENİDEN ÜRETİLİR ("Karışımı"
   → "İksiri", "Kalıntıları" → "Yadigârları"). Ek tanınmıyorsa ya da iki anlama geliyorsa sözcüğe DOKUNULMAZ:
   yanlış terim, bozuk Türkçeden iyidir.
Bulunamayan (hizmetin bambaşka çevirdiği) ad ya da terim olduğu gibi kalır; sayısı tanı için tutulur."""
from __future__ import annotations

import logging
import os
import re
import threading

log = logging.getLogger("oyun_cevirmeni.oyun_sozlugu")

# Programla gelen liste (her sürümde yenilenir; kullanıcının kendi satırları program klasöründeki dosyadadır)
SHIPPED_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "veri", "oyun_sozlugu.txt")

_VOWELS = "aeıioöuüâîû"
_BACK = "aıouâû"
_ROUND = "oöuü"
_VOICELESS = "fstkçşhp"
_WORD = r"A-Za-zÇĞİÖŞÜçğıöşüÂÎÛâîû0-9"


def tr_lower(text: str) -> str:
    """Türkçe küçük harf (uzunluk değişmez: "İ" → "i", "I" → "ı")."""
    return text.replace("İ", "i").replace("I", "ı").lower()


def _same_i(low: str) -> str:
    """Eşleştirme için: küçük harfe çevrilmiş yazıda "ı" ile "i" bir sayılır (uzunluk değişmez). Çevrilmeden kalmış
    BÜYÜK HARFLİ İngilizce sözcük Türkçe kuralla küçültülünce "RELIC" → "relıc" oluyor, sözlükteki "relic" ile
    tutmuyordu."""
    return low.replace("ı", "i")


def tr_upper(text: str) -> str:
    return text.replace("i", "İ").replace("ı", "I").upper()


def _last_vowel(text: str) -> str:
    for ch in reversed(tr_lower(text)):
        if ch in _VOWELS:
            return ch
    return "e"


def _attach(stem: str, pattern: str, soften: bool = True) -> str:
    """Eki sözcüğe uydurarak ekler. Kalıpta A (a/e), I (ı/i/u/ü), D (d/t); baştaki (y) (n) (s) kaynaştırma harfi
    yalnızca sözcük ünlüyle bitiyorsa konur. Çok heceli sözcüğün sonundaki k, ünlüyle başlayan ekten önce ğ olur
    (soften kapalıysa olmaz: özel adın yazılışı değişmez)."""
    out = stem
    low = tr_lower(stem)
    buffer = re.match(r"\((.)\)", pattern)
    if buffer:
        pattern = (buffer.group(1) if low[-1:] in _VOWELS else "") + pattern[3:]
    if soften and pattern[:1] in "AI" and low.endswith("k") and sum(ch in _VOWELS for ch in low) >= 2 \
            and low[-2:-1] in _VOWELS:
        out = out[:-1] + ("Ğ" if out[-1:].isupper() and out[-1:] != out[-1:].lower() and out.isupper() else "ğ")
    prev = _last_vowel(out)
    for ch in pattern:
        if ch == "A":
            ch = "a" if prev in _BACK else "e"
        elif ch == "I":
            back, rnd = prev in _BACK, prev in _ROUND
            ch = ("u" if rnd else "ı") if back else ("ü" if rnd else "i")
        elif ch == "D":
            ch = "t" if tr_lower(out)[-1:] in _VOICELESS else "d"
        if ch in _VOWELS:
            prev = ch
        out += ch
    return out


# Tanınan ekler: (eski sözcük ünlüyle mi bitiyor, ek) → üretim kalıpları. Çoğul + (iyelik) + durum.
_CASES = {"acc": "(y)I", "dat": "(y)A", "loc": "DA", "abl": "DAn", "gen": "(n)In", "ins": "(y)lA"}
_AFTER_POSS = {"acc": "nI", "dat": "nA", "loc": "ndA", "abl": "ndAn", "gen": "nIn", "ins": "ylA"}
_I = "[ıiuü]"
_A = "[ae]"
_CASE_RE = [("abl", f"[dt]{_A}n"), ("loc", f"[dt]{_A}"), ("gen", f"n?{_I}n"), ("ins", f"y?l{_A}"), ("acc", f"y?{_I}"),
            ("dat", f"y?{_A}")]
_POSS_CASE_RE = [("abl", f"nd{_A}n"), ("loc", f"nd{_A}"), ("gen", f"n{_I}n"), ("ins", f"yl{_A}"), ("acc", f"n{_I}"),
                 ("dat", f"n{_A}")]


def _parse_suffix(suffix: str, vowel_final: bool) -> list[tuple[bool, bool, str | None]]:
    """Ekin olası çözümlemeleri: [(çoğul, 3. kişi iyelik, durum ya da None)]. Tanınmıyorsa boş liste."""
    out = []
    plural = re.match(f"l{_A}r", suffix)
    for has_plural, rest in ((False, suffix), (True, suffix[3:])) if plural else ((False, suffix),):
        stem_vowel = vowel_final and not has_plural
        if not rest:
            out.append((has_plural, False, None))
            continue
        for case, pat in _CASE_RE:                               # doğrudan durum eki
            m = re.fullmatch(pat, rest)
            if not m:
                continue
            if case in ("acc", "dat", "ins") and rest[0] == "y" and not stem_vowel:
                continue                                          # (kaynaştırma harfi ünsüzden sonra gelmez)
            if case in ("acc", "dat") and rest[0] != "y" and stem_vowel:
                continue
            if case == "gen" and (rest[0] == "n") != stem_vowel:
                continue
            if case == "ins" and rest[0] != "y" and stem_vowel:
                continue
            out.append((has_plural, False, case))
        poss = re.match(f"s{_I}" if stem_vowel else _I, rest)    # iyelik (+ durum)
        if poss and (stem_vowel or rest[0] != "s"):
            tail = rest[poss.end():]
            if not tail:
                out.append((has_plural, True, None))
            else:
                for case, pat in _POSS_CASE_RE:
                    if re.fullmatch(pat, tail):
                        out.append((has_plural, True, case))
    return out


def _build(stem: str, plural: bool, poss: bool, case: str | None, soften: bool = True) -> str:
    out = stem
    if plural:
        out = _attach(out, "lAr", soften)
    if poss:
        out = _attach(out, "I" if plural else "(s)I", soften)
        if case:
            out = _attach(out, _AFTER_POSS[case], soften)
    elif case:
        out = _attach(out, _CASES[case], soften)
    return out


def name_suffix(old_word: str, suffix: str, name: str) -> str:
    """Çevrilmiş adın ekini (kesme imsiz) asıl ada uydurur: "Çamurdiş" + "i" → "u" (Mudtooth'u). Ad ünsüz harfle
    bitiyorsa ve ek tanınıyorsa yeniden üretilir; değilse ek olduğu gibi kalır (sondaki ünlü harf okunmuyor
    olabilir: "Wallace"; rakamla biten adın eki sayının okunuşuna göredir: "Ward 13'e")."""
    low = tr_lower(name)
    if not suffix or not low[-1:].isalpha() or low[-1:] in _VOWELS or not any(ch in _VOWELS for ch in low):
        return suffix
    forms = {_build(name, *p, soften=False) for p in _parse_suffix(tr_lower(suffix), tr_lower(old_word)[-1:] in _VOWELS)}
    return forms.pop()[len(name):] if len(forms) == 1 else suffix


def resuffix(old_stem: str, suffix: str, new_stem: str) -> str | None:
    """Eski sözcüğün (old_stem + suffix) ekini yeni sözcüğe göre yeniden üretir; emin olunamıyorsa None.

    >>> resuffix("Kalıntı", "ları", "Yadigâr")
    'Yadigârları'
    >>> resuffix("Karışım", "ı", "İksir")
    'İksiri'
    >>> resuffix("Kalıntı", "yı", "Yadigâr")
    'Yadigârı'"""
    suffix = tr_lower(suffix)
    if not suffix:
        return new_stem
    forms = {_build(new_stem, *p) for p in _parse_suffix(suffix, tr_lower(old_stem)[-1:] in _VOWELS)}
    return forms.pop() if len(forms) == 1 else None             # (tanınmadı ya da iki ayrı sonuç: dokunulmaz)


class Entry:
    __slots__ = ("english", "turkish", "avoid", "source_re")

    def __init__(self, english: str, turkish: str | None, avoid: tuple = ()):
        self.english, self.turkish, self.avoid = english, turkish, tuple(avoid)
        words = english.split()
        head, tail = rf"(?<![{_WORD}])", rf"(?![{_WORD}])"
        if turkish is None:
            # AD: yalnızca listede yazıldığı gibi, her sözcüğü büyük harfle başlayarak ya da TAMAMI BÜYÜK geçerse
            # addır. "Whispers" bir kişidir; "aberrant whispers" (fısıltılar) o kişi değildir. İyelik eki olabilir
            # ("Mudtooth's"), çoğul eki olmaz.
            forms = {tuple(words), tuple(w[:1].upper() + w[1:] for w in words), tuple(w.upper() for w in words)}
            body = "|".join(r"\s+".join(re.escape(w) for w in form) for form in sorted(forms))
            self.source_re = re.compile(head + f"(?:{body})" + r"(?:['’][sS])?" + tail)
        else:
            # TERİM: büyük-küçük harf ayrılmaz; İngilizce iyelik ve çoğul eki olabilir ("Relics", "Relic's")
            self.source_re = re.compile(head + r"\s+".join(re.escape(w) for w in words) + r"(?:'s|’s|s|es)?" + tail,
                                        re.IGNORECASE)

    @property
    def is_name(self) -> bool:
        return self.turkish is None

    def __repr__(self):                                          # pragma: no cover  (tanı)
        return f"Entry({self.english!r}, {self.turkish!r}, {self.avoid!r})"


OFF_MARK = "!"            # kullanıcının dosyasında: "!Ward 13" → programla gelen "Ward 13" girdisi kullanılmaz
MAX_ENGLISH = 60          # bundan uzun "İngilizce" bir sözlük girdisi değildir (cümle yapıştırılmış)


def parse_line(raw: str):
    """Dosyanın tek satırı: ("girdi", Entry) | ("kapali", İngilizcesi) | None (açıklama, boş ya da bozuk satır)."""
    line = raw.split("#", 1)[0].strip().lstrip("\ufeff")
    if not line:
        return None
    off = line.startswith(OFF_MARK)
    if off:
        line = line[len(OFF_MARK):]
    left, sep, right = line.partition("=")
    english = " ".join(left.split())
    if not english or len(english) > MAX_ENGLISH or not re.search(r"[A-Za-z]", english):
        return None
    if off:
        return "kapali", english
    if not sep:
        return "girdi", Entry(english, None)
    turkish, _, avoid = right.partition("|")
    turkish = " ".join(turkish.split())
    if not turkish:
        return None
    return "girdi", Entry(english, turkish, tuple(a for a in (" ".join(x.split()) for x in avoid.split(",")) if a))


def parse_file(text: str) -> tuple[list[Entry], set[str]]:
    """Sözlük dosyasının metninden (girdiler, kapatılan programla gelen girdilerin küçük harfli İngilizceleri).
    Bozuk satır atlanır."""
    entries, off = [], set()
    for raw in text.splitlines():
        got = parse_line(raw)
        if got is None:
            continue
        if got[0] == "kapali":
            off.add(got[1].lower())
        else:
            entries.append(got[1])
    return entries, off


def parse(text: str) -> list[Entry]:
    """Sözlük dosyasının metninden girdiler (bozuk satır ve "!" ile başlayan kapatma satırı atlanır)."""
    return parse_file(text)[0]


# --- arayüzden gelen yazı → dosya satırı ---------------------------------------------------------------------------
_SYNTAX = re.compile(r"[#=|\r\n\t]")


def clean_english(text: str) -> str:
    """Arayüzdeki "İngilizce" kutusunun yazısı: dosyanın kendi işaretleri (# = |) ve baştaki "!" atılır, boşluklar
    teke iner."""
    return " ".join(_SYNTAX.sub(" ", str(text or "")).split()).lstrip(OFF_MARK + " ")


def clean_turkish(text: str) -> str:
    return " ".join(_SYNTAX.sub(" ", str(text or "")).split())


def clean_avoid(text) -> tuple[str, ...]:
    """"Yanlış çıkanlar" kutusu: virgülle ayrılmış karşılıklar (yinelenen ve boş olan atılır)."""
    items = text if isinstance(text, (list, tuple)) else str(text or "").replace(";", ",").split(",")
    out: list[str] = []
    for item in items:
        item = clean_turkish(item)
        if item and tr_lower(item) not in [tr_lower(o) for o in out]:
            out.append(item)
    return tuple(out)


def check_entry(english: str, turkish: str | None) -> str:
    """Girdi geçerli mi? Geçerliyse boş dize, değilse kullanıcıya söylenecek neden. turkish None: çevrilmeyecek ad."""
    if not english:
        return "İngilizce kutusu boş: oyunda yazdığı gibi yazın."
    if not re.search(r"[A-Za-z]", english):
        return "İngilizce kutusunda en az bir harf olmalı."
    if len(english) > MAX_ENGLISH:
        return f"İngilizce kutusu çok uzun (en çok {MAX_ENGLISH} harf): cümle değil, ad ya da terim yazın."
    if turkish is not None and not turkish:
        return "Türkçe karşılığı yazın ya da ortadaki düğmeyle \"çevrilmez\" yapın."
    return ""


def format_entry(english: str, turkish: str | None, avoid=()) -> str:
    """Girdinin dosyadaki satırı."""
    if turkish is None:
        return english
    return f"{english} = {turkish}" + (" | " + ", ".join(avoid) if avoid else "")


class UserFile:
    """Kullanıcının sözlük dosyası, satır satır (programın içindeki sözlük penceresi bununla okur ve yazar).

    Açıklama satırlarına, boş satırlara ve tanınmayan satırlara dokunulmaz: girdi yerinde değişir, silinen girdinin
    satırı çıkar, yeni girdi sona eklenir. Dosya yoksa açıklamalı boş hâlinden başlanır; ilk kayıtta oluşur."""

    def __init__(self, path: str):
        self.path = str(path)
        self.lines: list[str] = []
        self.load()

    def load(self) -> None:
        try:
            with open(self.path, encoding="utf-8-sig", errors="replace") as f:
                text = f.read()
        except FileNotFoundError:
            text = GameGlossary.USER_TEMPLATE
        except OSError:
            log.warning("Oyun sözlüğü okunamadı: %s", self.path, exc_info=True)
            text = GameGlossary.USER_TEMPLATE
        self.lines = text.splitlines()

    def _kinds(self):
        """Her satır için (sıra, tür, küçük harfli İngilizce, Entry ya da None); girdi olmayan satırlar atlanır."""
        for i, raw in enumerate(self.lines):
            got = parse_line(raw)
            if got is None:
                continue
            if got[0] == "kapali":
                yield i, "kapali", got[1].lower(), None
            else:
                yield i, "girdi", got[1].english.lower(), got[1]

    def entries(self) -> list[Entry]:
        """Kullanıcının girdileri, dosyadaki sırayla (aynı İngilizce iki kez yazılmışsa ilki geçerlidir)."""
        seen, out = set(), []
        for _i, kind, key, entry in self._kinds():
            if kind == "girdi" and key not in seen:
                seen.add(key)
                out.append(entry)
        return out

    def disabled(self) -> set[str]:
        return {key for _i, kind, key, _e in self._kinds() if kind == "kapali"}

    def has(self, english: str) -> bool:
        key = english.lower()
        return any(kind == "girdi" and k == key for _i, kind, k, _e in self._kinds())

    @staticmethod
    def _tail(raw: str) -> str:
        """Satırın sonundaki açıklama ("  # not"), varsa: satır yeniden yazılırken korunur."""
        head, mark, note = raw.partition("#")
        return ("  #" + note) if mark and head.strip() else ""

    def set_entry(self, english: str, turkish: str | None, avoid=(), replace: str | None = None) -> None:
        """Girdiyi ekler ya da değiştirir. replace: değiştirilen satırın ESKİ İngilizcesi (İngilizcesi değişen girdi
        yerinde güncellenir, sona eklenmez)."""
        line = format_entry(english, turkish, tuple(avoid))
        old, new = (replace or english).lower(), english.lower()
        spots = [i for i, kind, key, _e in self._kinds() if kind == "girdi" and key in (old, new)]
        if spots:
            first = spots[0]
            self.lines[first] = line + self._tail(self.lines[first])
            for i in reversed(spots[1:]):                        # aynı girdinin öteki satırları (yinelenmiş)
                del self.lines[i]
            return
        if self.lines and self.lines[-1].strip() == "" and len(self.lines) > 1 and self.lines[-2].strip() == "":
            self.lines.pop()                                     # (sonda boş satırlar birikmesin)
        self.lines.append(line)

    def remove_entry(self, english: str) -> bool:
        key = english.lower()
        spots = [i for i, kind, k, _e in self._kinds() if kind == "girdi" and k == key]
        for i in reversed(spots):
            del self.lines[i]
        return bool(spots)

    def set_disabled(self, english: str, off: bool) -> None:
        """Programla gelen girdiyi kapatır (dosyaya "!İngilizce" satırı eklenir) ya da yeniden açar."""
        key = english.lower()
        spots = [i for i, kind, k, _e in self._kinds() if kind == "kapali" and k == key]
        if off and not spots:
            self.lines.append(OFF_MARK + english)
        elif not off:
            for i in reversed(spots):
                del self.lines[i]

    def save(self) -> bool:
        """Dosyayı yazar (önce yanına, sonra yerine: yarım yazılmış dosya kalmaz). Yazılamazsa False."""
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8", newline="") as f:
                f.write("\r\n".join(self.lines) + "\r\n")
            os.replace(tmp, self.path)
        except OSError:
            log.warning("Oyun sözlüğü yazılamadı: %s", self.path, exc_info=True)
            try:
                os.remove(tmp)
            except OSError:
                pass
            return False
        return True


def shipped_entries(default_path: str | None) -> list[Entry]:
    """Programla gelen listenin girdileri, dosyadaki sırayla (sözlük penceresi gösterir)."""
    if not default_path:
        return []
    try:
        with open(default_path, encoding="utf-8-sig", errors="replace") as f:
            return parse(f.read())
    except OSError:
        return []


def _shape(source: str, translation: str) -> str:
    """Karşılığı kaynağın harf düzenine sokar (TAMAMI BÜYÜK → TAMAMI BÜYÜK, küçük → küçük)."""
    letters = [ch for ch in source if ch.isalpha()]
    if len(letters) >= 2 and all(ch.isupper() for ch in letters):
        return tr_upper(translation)
    if letters and all(ch.islower() for ch in letters):
        return tr_lower(translation)
    return translation


def _find(haystack_low: str, needle: str):
    """needle'ın (sözcük ya da söz öbeği) çevirideki yerleri: [(başlangıç, öbeğin sonu, ekin sonu)]. Sözcük başında
    başlamalı; ardından harf (ek) ya da kesme imi + ek gelebilir."""
    pat = rf"(?<![{_WORD}])" + r"\s+".join(re.escape(w) for w in _same_i(tr_lower(needle)).split()) \
        + rf"(['’]?[{_WORD}]*)"
    return [(m.start(), m.start(1), m.end()) for m in re.finditer(pat, _same_i(haystack_low))]


class GameGlossary:
    """Sözlük dosyaları ve çeviriye uygulanması. Dosya değişince (en çok 2 sn'de bir bakılır) yeniden okunur."""

    CHECK_S = 2.0
    USER_FILE = "oyun_sozlugu.txt"
    USER_TEMPLATE = (
        "# Oyun sözlüğü (kendi eklemeleriniz). Programla gelen listeye ek olarak kullanılır; güncelleme bu dosyaya\n"
        "# dokunmaz. Her satır bir girdidir; # ile başlayan satır açıklamadır.\n"
        "#\n"
        "#   Mudtooth                    çevrilmeyecek ad (olduğu gibi kalır)\n"
        "#   Relic = Kalıntı             sabit karşılık\n"
        "#   Relic = Kalıntı | Yadigar   | işaretinden sonrası: çeviride görülürse düzeltilecek yanlış karşılıklar\n"
        "#\n"
        "# Adı oyunda yazıldığı gibi, büyük harfle başlayarak yazın: küçük harfle geçen aynı sözcük ad sayılmaz.\n"
        "# Dosyayı kaydedince program birkaç saniye içinde kendiliğinden yeniden okur.\n"
        "\n")

    def __init__(self, default_path: str | None, user_path: str | None):
        self.default_path, self.user_path = default_path, user_path
        self._lock = threading.Lock()
        self._entries: list[Entry] = []
        self._by_key: dict[str, Entry] = {}
        self._words: frozenset = frozenset()
        self._stamp = None
        self._checked = 0.0
        self._found: tuple[str, ...] = ()          # programın bu oyunda kendi bulduğu adlar (bkz. ad_bul.py)
        self.counts: dict[str, int] = {}

    # --- dosyalar ---------------------------------------------------------------------------------------------------
    def ensure_user_file(self) -> str | None:
        """Kullanıcının dosyası yoksa açıklamalı boş hâliyle oluşturur; yolunu döndürür."""
        path = self.user_path
        if not path:
            return None
        try:
            if not os.path.exists(path):
                with open(path, "w", encoding="utf-8", newline="\r\n") as f:
                    f.write(self.USER_TEMPLATE)
        except OSError:
            log.warning("Oyun sözlüğü dosyası oluşturulamadı: %s", path, exc_info=True)
            return None
        return path

    def _files_stamp(self):
        stamp = []
        for path in (self.user_path, self.default_path):
            try:
                st = os.stat(path) if path else None
            except OSError:
                st = None
            stamp.append(None if st is None else (st.st_mtime_ns, st.st_size))
        return tuple(stamp)

    def set_found(self, names) -> None:
        """Programın kendi bulduğu adlar: en düşük öncelikle sözlüğe katılır (kullanıcının ve programla
        gelen girdiler önce gelir; kullanıcının "!Ad" diye kapattığı ad kullanılmaz)."""
        names = tuple(names or ())
        if names != self._found:
            self._found = names
            self.refresh(force=True)

    def refresh(self, now: float = 0.0, force: bool = False) -> None:
        if not force and now and now - self._checked < self.CHECK_S:
            return
        self._checked = now
        stamp = self._files_stamp()
        if stamp == self._stamp and not force:
            return
        entries: list[Entry] = []
        off: set[str] = set()
        for path in (self.user_path, self.default_path):         # kullanıcının girdisi önce gelir
            if not path:
                continue
            try:
                with open(path, encoding="utf-8-sig", errors="replace") as f:
                    found, closed = parse_file(f.read())
            except FileNotFoundError:
                continue
            except OSError:
                log.warning("Oyun sözlüğü okunamadı: %s", path, exc_info=True)
                continue
            if path == self.user_path:
                off = closed                                     # (kapatma satırı yalnız kullanıcının dosyasında)
                entries.extend(found)
            else:
                entries.extend(e for e in found if e.english.lower() not in off)
        own = len(entries)
        entries.extend(Entry(name, None) for name in self._found if name.lower() not in off)
        by_key: dict[str, Entry] = {}
        for e in entries:
            by_key.setdefault(e.english.lower(), e)              # (İngilizce anahtar: "RELIC".lower() == "relic")
        ordered = sorted(by_key.values(), key=lambda e: -len(e.english))   # uzun girdi önce ("Ward 13", "Ward")
        words = frozenset(w.lower() for e in ordered for w in re.findall(r"[A-Za-z]+", e.english))
        with self._lock:
            self._entries, self._by_key, self._stamp, self._words = ordered, by_key, stamp, words
        log.info("Oyun sözlüğü: %d girdi (%d ad, %d terim)%s", len(ordered), sum(e.is_name for e in ordered),
                 sum(not e.is_name for e in ordered),
                 f"; {len(by_key) - len({e.english.lower() for e in entries[:own]})} adı program buldu"
                 if self._found else "")

    def __len__(self) -> int:
        return len(self._entries)

    def words(self) -> frozenset:
        """Girdilerin İngilizce sözcükleri (küçük harfle). Okuyucunun harf düzeltmesi bunlara dokunmaz (bkz.
        sozcukler.fix_confusions): sözlüğe yazılan ad, bir İngilizce sözcüğe bir harf uzak diye değiştirilmesin."""
        return self._words

    def _count(self, name: str) -> None:
        with self._lock:
            self.counts[name] = self.counts.get(name, 0) + 1

    def take_counts(self) -> dict:
        with self._lock:
            out, self.counts = self.counts, {}
        return out

    # --- kullanım ---------------------------------------------------------------------------------------------------
    def label(self, text: str) -> str | None:
        """Yazının TAMAMI bir girdiyse çevirisi (ad ise yazının kendisi); değilse None."""
        clean = " ".join((text or "").split())
        if not clean or len(clean) > 60:
            return None
        key = clean.lower()
        e = self._by_key.get(key)
        plural = False
        if e is None and key.endswith("s") and not key.endswith("ss"):
            e = self._by_key.get(key[:-1])                       # "Relics"
            plural = e is not None and not e.is_name
            if e is not None and e.is_name:
                e = None
        if e is None:
            return None
        if e.is_name and not e.source_re.fullmatch(clean):
            return None                                          # ("whispers": küçük harfle yazılan, ad değildir)
        self._count("yazının tamamı")
        if e.is_name:
            return clean
        return _shape(clean, _attach(e.turkish, "lAr") if plural else e.turkish)

    def matches(self, source: str) -> list[Entry]:
        """Yazıda geçen girdiler (uzun olan önce; birinin içinde kalan öteki sayılmaz: "Ward 13" varken "Ward")."""
        if not self._entries or not source:
            return []
        found, taken = [], []
        for e in self._entries:
            for m in e.source_re.finditer(source):
                if any(m.start() < b and a < m.end() for a, b in taken):
                    continue
                taken.append((m.start(), m.end()))
                found.append(e)
                break
        return found

    def apply(self, source: str, translation: str, renderings) -> str:
        """Çeviriyi sözlüğe göre düzeltir. renderings(İngilizce) → çeviri hizmetinin o sözü TEK BAŞINA nasıl
        çevirdiği (bilinen bütün karşılıklar; yoksa boş liste).

        Terim çeviride İngilizcesiyle bırakılmışsa da karşılığı konur. Örnek: Microsoft aynı
        ekranda "Relic"i bir yerde "Kalıntı", bir yerde "Relik" yaptı, bir yerde olduğu gibi bıraktı ("Relic
        kullanırken, Stagger'ı 1 azaltın"); sözlükteki "Relic = Kalıntı" son ikisinde işlemedi. Yazının TAMAMI
        çevrilmeden gelmişse (hizmet onu ad saymış) dokunulmaz."""
        entries = self.matches(source)
        if not entries or not translation:
            return translation
        out = translation
        untouched = tr_lower(" ".join(translation.split())) == tr_lower(" ".join(source.split()))
        for e in entries:
            want = e.english if e.is_name else e.turkish
            low = tr_lower(out)
            if _find(low, want):
                continue                                         # çeviri zaten doğru
            wrong = list(e.avoid)
            try:
                wrong += [r for r in renderings(e.english) if r]
            except Exception:                                    # (sözlük yardımcıdır: çeviri olduğu gibi kalır)
                log.debug("Sözlük: karşılık öğrenilemedi", exc_info=True)
            cands = sorted({" ".join(w.split()) for w in wrong}, key=len, reverse=True)
            if not e.is_name and not untouched:
                cands.append(e.english)                          # (en son: çevrilmeden kalmış terim)
            done = False
            for cand in cands:
                if not cand or tr_lower(cand) == tr_lower(want):
                    continue
                fixed = self._swap(out, cand, want, e.is_name)
                if fixed is not None:
                    out, done = fixed, True
                    break
            self._count(("ad düzeltildi" if e.is_name else "terim düzeltildi") if done else
                        ("ad bulunamadı" if e.is_name else "terim bulunamadı"))
        return out

    @staticmethod
    def _swap(text: str, wrong: str, want: str, is_name: bool) -> str | None:
        """text içindeki wrong (ekleriyle) yerine want koyar; hiçbiri değiştirilemediyse None."""
        low = tr_lower(text)
        spots = _find(low, wrong)
        if not spots:
            return None
        out, last, changed = [], 0, False
        for start, stem_end, end in spots:
            if start < last:
                continue
            seen = text[start:stem_end]
            suffix = text[stem_end:end]
            new = _shape(seen, want) if not is_name and seen[:1].islower() else want
            if seen.isupper() and len(seen) > 1 and not is_name:
                new = tr_upper(want)
            if is_name:
                tail = suffix.lstrip("'’")
                word = new + ("'" + name_suffix(seen, tail, new) if tail else "")
            else:
                tail = suffix.lstrip("'’")
                word = resuffix(seen, tail, new)
                if word is None:
                    continue                                     # ek tanınmadı: bu sözcüğe dokunulmaz
                if seen.isupper() and len(seen) > 1:
                    word = tr_upper(word)
            out.append(text[last:start])
            out.append(word)
            last, changed = end, True
        if not changed:
            return None
        out.append(text[last:])
        return "".join(out)
