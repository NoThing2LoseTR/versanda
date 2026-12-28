"""Bilinen İngilizce sözcükler: aynı yazının iki okunuşundan hangisinin doğru olduğuna karar vermek için.

Ekran okuma (OCR) kıpırdayan, parlak bir sahnenin üstündeki altyazıyı okumadan okumaya başka verebiliyor. Örnek
(Remnant 2, Cass'in dükkânı: altyazının hemen arkasında parlayan bir bıçak): doğru okunan "Hey! You're
back. What can I do to help?" yarım saniye sonra "Hey! Youl ack. What can I do to help?" okundu; program "iki okunuştan
sonraki geçerlidir" deyip doğru çeviriyi ("Geri döndün") yanlışıyla ("Kabul et") değiştirdi. Tersi de oluyor (örnek:
ilk okunuş "Tm a ways Is here…", sonraki "I'm always here…"). Okunuşun BİÇİMİ ikisini ayırt edemiyor: "Youl" da "ack"
da harflerden oluşan düzgün görünüşlü parçalar. Ayırt eden, sözcüğün İngilizcede var olup olmadığıdır.

Burada yalnızca bu soru yanıtlanır: iki okunuşun BİRBİRİNDEN FARKLI yerlerinde hangisinde daha çok bilinmeyen sözcük
var (bkz. verdict)? Oyuna özgü adlar ("Mudtooth", "Bulwark") listede yoktur; iki okunuşta da aynı durduklarından
sonucu etkilemezler. Liste yalnızca İngilizce içindir: ekran başka dilde okunuyorsa kullanılmaz (çağıran bakar).

Liste (veri/sozcukler_en.txt, ~31 bin sözcük) wordfreq 3.1.1 verisinden üretilmiştir (bkz. veri/LISANS.txt): İngilizcede
milyonda en az ~0,8 kez geçen sözcükler; üç harflilerde eşik daha yüksek (OCR kırıntıları "ack", "lik", "tbe", "aud"
ağ yazılarında seyrek de olsa geçer), bir ve iki harfliler elle yazılmış kısa listeden (aşağıda)."""
from __future__ import annotations

import difflib
import logging
import pathlib
import re
import threading

log = logging.getLogger(__name__)

DATA = pathlib.Path(__file__).with_name("veri") / "sozcukler_en.txt"

# Gündelik İngilizce bir ve iki harfli sözcükler (OCR kırıntısı "re", "te", "ll", "ve", "th" bunlardan değil; ağ
# yazılarında hepsi sık geçtiği için sıklık listesi burada işe yaramaz)
_ONE = frozenset("aio")
_TWO = frozenset((
    "am", "an", "as", "at", "be", "by", "do", "eh", "er", "go", "ha", "he", "hi", "hm", "if", "in", "is", "it",
    "me", "mm", "my", "no", "of", "oh", "ok", "on", "or", "ow", "ox", "so", "to", "uh", "um", "up", "us", "we",
    "ya", "ye", "yo", "ah", "aw", "ma", "pa", "id", "ad", "ax", "ex", "lo", "em", "ol"))
# Sözcüğün sonuna eklenen kısaltmalar: "stew's", "you're", "it'd", "answer'm" ("don't" gibi olağanları listede var)
_CLITICS = ("n't", "'re", "'ll", "'ve", "'s", "'d", "'m")
_NT_BASES = frozenset(("ca", "wo", "sha", "ai"))          # can't, won't, shan't, ain't

_SPLIT = re.compile(r"[\s\u2014\u2013\-/]+|\.{2,}|\u2026")   # boşluk, tire, uzun tire, eğik çizgi, üç nokta
_EDGE = re.compile(r"^[^A-Za-z0-9']+|[^A-Za-z0-9']+$")

_words: frozenset | None = None
_failed = False
_lock = threading.Lock()


def load() -> frozenset:
    """Sözcük listesi (ilk çağrıda dosyadan okunur). Dosya yoksa ya da okunamıyorsa boş küme: o zaman hiçbir karar
    verilmez (verdict 0 döner), program eskisi gibi çalışır."""
    global _words, _failed
    if _words is not None:
        return _words
    with _lock:
        if _words is None:
            try:
                text = DATA.read_text(encoding="utf-8")
                _words = frozenset(w for w in text.split() if w)
            except OSError as exc:
                _words = frozenset()
                if not _failed:
                    _failed = True
                    log.warning("İngilizce sözcük listesi okunamadı (%s): okunuşlar sözlükle karşılaştırılmayacak", exc)
    return _words


def available() -> bool:
    return bool(load())


def tokens(text: str) -> list[str]:
    """Yazının sözcükleri: küçük harf, kenarlarındaki noktalama atılmış. Sayı içeren parçalar ("30s", "x44",
    "10%") ve harfi olmayanlar atlanır (ne bilinen ne bilinmeyen: sayılmazlar)."""
    out = []
    for raw in _SPLIT.split((text or "").replace("\u2019", "'").replace("\u2018", "'")):
        tok = _EDGE.sub("", raw).strip("'").lower()
        if not tok or any(ch.isdigit() for ch in tok) or not any(ch.isalpha() for ch in tok):
            continue
        out.append(tok)
    return out


def known(tok: str) -> bool:
    """Bu (tokens ile ayrılmış, küçük harfli) parça bilinen bir İngilizce sözcük mü?"""
    words = load()
    if len(tok) == 1:
        return tok in _ONE
    if len(tok) == 2:
        return tok in _TWO
    if tok in words:
        return True
    for suffix in _CLITICS:
        if tok.endswith(suffix) and len(tok) > len(suffix):
            base = tok[:-len(suffix)]
            if suffix == "n't" and base in _NT_BASES:
                return True
            return known(base)
    return False


def unknown_count(text: str) -> int:
    """Yazıdaki bilinmeyen sözcüklerin sayısı (liste yoksa 0)."""
    if not load():
        return 0
    return sum(1 for t in tokens(text) if not known(t))


def verdict(new: str, old: str) -> int:
    """Aynı yazının iki okunuşu: yenisi sözlüğe göre daha mı düzgün (+1), daha mı bozuk (-1), bilinmiyor mu (0)?

    Yalnızca iki okunuşun birbirinin YERİNE geçen parçalarına bakılır ("You're back" ↔ "Youl ack"); bir okunuşta
    olup ötekinde hiç olmayan parçalar (uzayan yazı, eksik okunan satır) sayılmaz: onlar okunuşun doğruluğunu değil
    eksiksizliğini gösterir, ona başka kurallar bakar. Farklı parçalarında bilinmeyen sözcüğü az olan daha düzgündür;
    eşitse karar yok."""
    if not load():
        return 0
    bad_old = bad_new = 0
    for old_part, new_part in _replaced(new, old):
        if not _alike(old_part, new_part):
            continue                      # başka bir sözcük ("FIRE" → "SHOCK"): okunuş farkı değil, bkz. changed_words
        bad_old += sum(1 for t in old_part if not known(t))
        bad_new += sum(1 for t in new_part if not known(t))
    return (bad_new < bad_old) - (bad_new > bad_old)


_RAW_WORD = re.compile(r"^([^A-Za-z0-9]*)(.*?)([^A-Za-z0-9]*)$", re.S)

# --- Okunuşun noktalaması --------------------------------------------------------------------------------
# Noktayla yazılan kısaltmalar: ardından küçük harfle sürebilir ("etc. and", "vs. the").
_ABBREV = frozenset((
    "etc", "vs", "approx", "no", "nos", "lv", "lvl", "min", "max", "sec", "secs", "mr", "mrs", "ms", "dr", "st",
    "jr", "sr", "inc", "ltd", "co", "fig", "vol", "pp", "est", "avg", "dept", "gen", "col", "sgt", "capt", "lt",
    "cmdr", "prof", "misc", "temp", "ex", "al"))
# Büyüğü ile küçüğü aynı biçimde olan harfler: OCR cümle başındaki büyük harfi küçük okuyabilir ("Sure. so…").
_SAME_SHAPE = frozenset("ckopsuvwxz")
_OPENERS = "\"'“‘(["
_DOUBLE_END = re.compile(r"(?<![.?!])([.?!])\1(?=[\"'”’)\]]*\s*$)")
_STRAY_I = re.compile(r"^([\"'“‘(\[]*)I([A-Z][a-z]{2,})(.*)$", re.S)


# --- Kesme imi okunmamış "I" kısaltmaları -------------------------------------------------------------------
_I_FORMS = {"Ive": "I've", "Im": "I'm"}                       # kendi başına sözcük değil: her yerde
_I_LOWER_L = re.compile(r"^l(?='(?:m|ll|ve|d)$)")              # "l'm", "l'll": büyük I küçük l okunmuş
_I_START = {"Tll": "I'll", "lll": "I'll", "Tm": "I'm", "lm": "I'm", "Tve": "I've", "lve": "I've"}   # cümle başında
# "Ill" hasta demektir de: yalnızca ardından bunlardan biri geliyorsa "I'll" ("Ill have more tales", "Ill warn you")
_ILL_NEXT = frozenset((
    "be", "have", "get", "go", "take", "see", "tell", "give", "do", "make", "let", "keep", "need", "show", "find",
    "help", "warn", "try", "say", "bet", "call", "come", "wait", "kill", "pay", "never", "just", "always", "admit",
    "bring", "leave", "send", "check", "put", "ask", "look", "stay", "start", "stop", "think", "know", "miss", "meet",
    "talk", "handle", "hold", "watch", "buy", "sell", "trade", "fix", "throw", "run", "walk", "fight", "die",
    "remember", "pass", "gladly", "still", "only", "even", "also", "probably"))
_SENTENCE_END = ".!?…:"


def fix_i_forms(text: str) -> str:
    """Kesme imi okunmamış "I" kısaltmalarını düzeltir: "nothing Ive ever seen" → "I've", "Im" → "I'm",
    "l'm" → "I'm"; cümle başında, ardından küçük harfli sözcük geliyorsa "Tll have" → "I'll have" (büyük I, T ya
    da l okunmuş), "Ill have" → "I'll have" (yalnızca ardından sık kullanılan bir fiil geliyorsa: "Ill" hasta da
    demek).

    Örnekler: "…Ill have more tales for you later." / "…hear? Tll have more
    tales…" / "…like nothing Ive ever seen-might…". Çeviri çoğu kez yine anlaşılır çıkıyor ama aynı altyazının iki
    okunuşu iki ayrı yazı sayılıp iki kez çevriliyor (çevrim içinde iki istek), çevrim dışı model de kesmesiz
    kısaltmayı yanlış çevirebiliyor.

    Yalnızca ÇEVİRİYE GİDEN yazıya uygulanır (bkz. ScreenWorker._for_translation), okunuşun kendisine değil:
    okunuşlar karşılaştırılırken "Tm" gibi bilinmeyen parça, o okunuşun bozuk olduğunu gösteren ipucudur ("Tm a ways
    Is here…" okunuşunun yerine sonraki doğru okunuş hemen geçebilsin; bkz. verdict)."""
    toks = text.split(" ")
    changed = False
    for i, tok in enumerate(toks):
        m = _RAW_WORD.match(tok)
        lead, core, trail = m.group(1), m.group(2), m.group(3)
        core = core.replace("\u2019", "'")
        if not core:
            continue
        new = _I_FORMS.get(core)
        if new is None and _I_LOWER_L.match(core):
            new = "I" + core[1:]
        if new is None and (core in _I_START or core == "Ill"):
            before = toks[i - 1].rstrip("\"'”’)]") if i else ""
            nxt = _EDGE.sub("", toks[i + 1]) if i + 1 < len(toks) else ""
            starts = not before or before[-1] in _SENTENCE_END or before.endswith(",")
            if core == "Ill":
                if nxt.lower() in _ILL_NEXT and nxt[:1].islower():
                    new = "I'll"
            elif starts and nxt[:1].islower() and nxt.isalpha():
                new = _I_START[core]
        if new is not None and new != core:
            toks[i] = lead + new + trail
            changed = True
    return " ".join(toks) if changed else text


# Kesme imi okunmamış öteki kısaltmalar. Yalnızca kendi başına İngilizce sözcük OLMAYANLAR: "wont", "cant",
# "well", "hell", "its", "were", "ill", "id" burada yok (onlar sözcük; "Ill" için bkz. fix_i_forms).
_NO_APOS = {
    "itll": "it'll", "dont": "don't", "youre": "you're", "thats": "that's", "whats": "what's", "theres": "there's",
    "isnt": "isn't", "wasnt": "wasn't", "didnt": "didn't", "doesnt": "doesn't", "couldnt": "couldn't",
    "wouldnt": "wouldn't", "shouldnt": "shouldn't", "youll": "you'll", "theyre": "they're", "youve": "you've",
    "thatll": "that'll", "arent": "aren't", "werent": "weren't", "hasnt": "hasn't", "havent": "haven't",
    "hadnt": "hadn't", "theyll": "they'll", "theyve": "they've", "heres": "here's", "wouldve": "would've",
    "couldve": "could've", "shouldve": "should've"}


def fix_apostrophes(text: str) -> str:
    """Kesme imi okunmamış kısaltmayı düzeltir: "itll keep you on your feet" → "it'll keep you…", "Dont" →
    "Don't". Yalnızca küçük harfli ya da baş harfi büyük sözcükte (BÜYÜK HARFLİ etikete dokunulmaz). Kesme imsiz
    hâli başka bir sözcük olanlar ("well", "were", "ill", "its", "wont", "cant", "id") listede YOKTUR.
    fix_i_forms gibi yalnızca ÇEVİRİYE GİDEN yazıya uygulanır.

    Örnek: "…once you get used to the smell. itll keep you on your feet for days."."""
    toks = text.split(" ")
    changed = False
    for i, tok in enumerate(toks):
        m = _RAW_WORD.match(tok)
        lead, core, trail = m.group(1), m.group(2), m.group(3)
        new = _NO_APOS.get(core.lower())
        if new is None:
            continue                 # (listedekilerin hiçbiri kesme imsiz hâliyle başka bir sözcük değil)
        if core[:1].isupper() and core[1:].islower():
            new = new[0].upper() + new[1:]
        elif not core.islower():
            continue
        toks[i] = lead + new + trail
        changed = True
    return " ".join(toks) if changed else text


# Okuyucunun sık karıştırdığı harfler: (yanlış okunan, olabilecek doğru). BAŞTA olanlar yalnızca sözcüğün ilk
# harfinde denenir (büyük I ile küçük l, J: "lron" → "Iron", "Jnspect" → "Inspect", "Jike" → "like"); GÜÇLÜ olanlar
# (biçimi neredeyse aynı) her yerde; ZAYIF olanlar yalnızca en az CONFUSED_MIN_WEAK harfli sözcükte.
_CONFUSED_START = (("J", "l"), ("J", "I"), ("l", "I"))
_CONFUSED_STRONG = (("I", "l"), ("i", "l"), ("l", "i"), ("j", "l"), ("rn", "m"), ("m", "rn"), ("vv", "w"), ("cl", "d"))
_CONFUSED_WEAK = (("y", "v"), ("v", "y"), ("c", "e"), ("e", "c"), ("u", "v"), ("v", "u"), ("n", "h"), ("h", "n"),
                  ("f", "t"), ("t", "f"), ("w", "l"))
CONFUSED_MIN = 4
CONFUSED_MIN_WEAK = 6
CONFUSED_CONTEXT = 2       # sözcüğün çevresinde en az bu kadar bilinen İngilizce sözcük olmalı (baştaki harf hariç)


def _confusion_fix(core: str) -> tuple[str, bool] | None:
    """core (bilinmeyen, yalnız harf) tek bir karıştırılan harfi değiştirilince bilinen TEK bir sözcük oluyorsa
    (o sözcük, değişiklik ilk harfte mi)."""
    found: dict[str, bool] = {}

    def try_at(at: int, wrong: str, right: str, start: bool) -> None:
        cand = core[:at] + right + core[at + len(wrong):]
        if known(cand.lower()):
            found[cand] = found.get(cand, False) or start

    for wrong, right in _CONFUSED_START:
        if core.startswith(wrong) and core[1:].islower():
            try_at(0, wrong, right, True)
    pairs = _CONFUSED_STRONG + (_CONFUSED_WEAK if len(core) >= CONFUSED_MIN_WEAK else ())
    for wrong, right in pairs:
        at = core.find(wrong)
        while at >= 0:
            try_at(at, wrong, right, False)
            at = core.find(wrong, at + 1)
    if len({c.lower() for c in found}) != 1:
        return None
    best = min(found, key=lambda c: (not found[c], c))
    return best, found[best]


def fix_confusions(text: str, keep=None) -> str:
    """Bilinmeyen bir sözcük, okuyucunun sık karıştırdığı TEK bir harfi değiştirilince bilinen TEK bir
    sözcüğe dönüşüyorsa o sözcük alınır: "Trayeler" → "Traveler", "Jike" → "like", "Hmrn" → "Hmm". Birden çok aday
    varsa, sözcük BÜYÜK HARFLİYSE, içinde harf dışında bir şey varsa ya da çok kısaysa dokunulmaz (özel adlar:
    "Mudtooth", "Yaesha", "Cass" hiçbir adaya dönüşmez). Değişiklik sözcüğün ilk harfinde değilse yazının
    çevresinde en az iki bilinen İngilizce sözcük de aranır.

    Yalnızca ÇEVİRİYE GİDEN yazıya uygulanır (bkz. ScreenWorker._for_translation): okunuşun kendisi değişmez,
    okunuşlar karşılaştırılırken bilinmeyen sözcük "bu okunuş bozuk" ipucu olarak kalır.

    keep: dokunulmayacak sözcükler (küçük harfle). Oyun sözlüğündeki adlar buradan verilir: kullanıcının yazdığı ad,
    bir İngilizce sözcüğe bir harf uzak diye değiştirilmez (değişirse sözlük de onu tanıyamaz).

    Örnek: "What's on your mind, Trayeler?" → "Aklında ne var Trayeler?" (1,1 sn ekranda)."""
    if not load():
        return text
    toks = text.split(" ")
    changed = False
    for i, tok in enumerate(toks):
        m = _RAW_WORD.match(tok)
        lead, core, trail = m.group(1), m.group(2), m.group(3)
        if len(core) < CONFUSED_MIN or not core.isalpha() or not core.isascii():
            continue
        if not (core.islower() or (core[:1].isupper() and core[1:].islower())):
            continue
        if known(core.lower()) or (keep and core.lower() in keep):
            continue
        fix = _confusion_fix(core)
        if fix is None or fix[0] == core:
            continue
        new, at_start = fix
        if not at_start:
            # Çevresi İngilizce değilse dokunma: başka dilde bir yazının sözcüğü (Windows'un arama kutusundaki
            # Türkçe yazı) rastlantıyla bir İngilizce sözcüğe bir harf uzak olabilir
            around = sum(1 for j, other in enumerate(toks) if j != i for t in tokens(other) if known(t))
            if around < CONFUSED_CONTEXT:
                continue
        toks[i] = lead + new + trail
        changed = True
    return " ".join(toks) if changed else text


# TAMAMI BÜYÜK yazılmış kısa menü yazısı ("START GAME", "MATCHMAKING REGION"): büyük harflerde karışan çiftler. Son
# harf küçük okunmuş olabilir ("RECIOh": N harfi "h" gibi).
_CAPS_CONFUSED = {"C": "G", "G": "C", "O": "QD", "Q": "O", "D": "O", "H": "N", "N": "H", "h": "N", "n": "N",
                  "I": "L", "L": "I", "l": "I", "U": "V", "V": "U"}
CAPS_MAX_WORDS = 5      # en çok bu kadar sözcüklü yazı "menü yazısı" sayılır
CAPS_MIN = 5            # düzeltilecek sözcük en az bu kadar harfli
# "CAME" de bilinen bir sözcüktür: yalnızca yanındaki sözcük oyun menüsünün sözcüğüyse "GAME" olur ("HE CAME BACK" kalır)
_BEFORE_GAME = frozenset(("start", "new", "load", "save", "quit", "exit", "join", "leave", "end", "continue", "resume",
                          "host", "find", "create", "restart", "pause", "custom", "private", "public"))
_AFTER_GAME = frozenset(("over", "mode", "modes", "settings", "options", "menu", "speed", "difficulty", "saved", "paused"))


def _caps_fix(core: str, changes: int) -> str | None:
    """core (bilinmeyen, büyük harfli) en çok changes harfi değiştirilince bilinen TEK bir sözcük oluyorsa o sözcük.
    Az değişiklikle bulunan önce gelir."""
    level = {core}
    for _ in range(changes):
        level = {w[:i] + new + w[i + 1:] for w in level for i, ch in enumerate(w) for new in _CAPS_CONFUSED.get(ch, "")}
        found = {w.upper() for w in level if w.isupper() and known(w.lower())}
        if found:
            return found.pop() if len(found) == 1 else None
    return None


def fix_caps_label(text: str, keep=None) -> str:
    """TAMAMI BÜYÜK kısa menü yazısındaki harf karışmasını düzeltir: "START CAME" → "START GAME", "MATCHMAKING RECIOh"
    → "MATCHMAKING REGION". Yazıda düzeltilen sözcükten başka bilinen bir sözcük de olmalıdır (tek başına duran büyük
    harfli sözcük oyunun uydurma adı olabilir). Düzgün büyük harfli sözcükte bir, harf boyu bozuk sözcükte ("RECIOh")
    iki harf değişebilir. keep: dokunulmayacak sözcükler (oyun sözlüğündeki adlar, küçük harfle)."""
    toks = (text or "").split(" ")
    if not 2 <= len(toks) <= CAPS_MAX_WORDS or not load():
        return text
    parts = [_RAW_WORD.match(t).groups() for t in toks]
    cores = [p[1] for p in parts]
    letters = [c for c in cores if any(ch.isalpha() for ch in c)]
    if not any(c.isupper() and len(c) > 1 for c in letters) \
            or not all(c.isupper() or (len(c) >= CAPS_MIN and c[:-1].isupper()) for c in letters):
        return text
    out = list(cores)
    for i, core in enumerate(cores):
        if not core.isalpha() or not core.isascii() or (keep and core.lower() in keep):
            continue
        if core == "CAME":
            if (i and cores[i - 1].lower() in _BEFORE_GAME) \
                    or (i == 0 and len(cores) > 1 and cores[1].lower() in _AFTER_GAME):
                out[i] = "GAME"
            continue
        if len(core) < CAPS_MIN or (core.isupper() and known(core.lower())):
            continue
        if not any(j != i and len(c) > 2 and known(c.lower()) for j, c in enumerate(cores)):
            continue
        out[i] = _caps_fix(core, 1 if core.isupper() else 2) or core
    if out == cores:
        return text
    return " ".join(lead + new + trail for (lead, _core, trail), new in zip(parts, out))


def tidy(text: str) -> str:
    """Okunuşta satır okuyucunun (ve Windows'un) sık yaptığı üç noktalama hatasını düzeltir; sözcük listesi
    yoksa yazı olduğu gibi döner.

    Görülen örnekler:
      - cümlenin ortasına giren nokta: "It'll keep you on your. feet for days." (satır sonundaki "your"un ardına;
        Google "Seni kendi yolunda tutacak. günlerce ayak." diye iki cümle çevirdi), önceki oturumlarda "Not a.
        human one", "A fix to what. ails you", "once. you get used to". Kayıtlardaki "nokta + küçük harf" 10
        örneğin 7'sinde nokta yanlış; kalan ikisinde nokta doğru, ardındaki büyük harf küçük okunmuş ("is. l'm",
        "unusual. itis": ardındaki sözcük bilinen sözcük değil). Kural: bilinen bir sözcükten sonra gelen TEK nokta,
        ardından küçük harfle başlayan bilinen bir sözcük geliyorsa atılır. Kısaltmadan sonra ("etc. and"), üç
        noktada, sayıdan sonra atılmaz; ardındaki sözcüğün ilk harfi büyüğüyle aynı biçimdeyse (c, k, o, p, s, u,
        v, w, x, z) ya da tek harfse de atılmaz: orada nokta doğru, büyük harf yanlış okunmuş olabilir.
      - sondaki çift im: "…what you're looking for..", "…on your feet for days..", "Have you met Dwell yet??"
        (kayıtlardaki beş örneğin beşinde de ekranda tek im var): teke iner. Üç nokta olduğu gibi kalır.
      - yazının başına yapışan çizgi: "IGreetings, Traveler!" ("Yüce Yolcu!" diye çevrildi): ilk sözcük "I" +
        büyük harfle başlayan bilinen bir sözcükse ve bütünü bilinen sözcük değilse "I" atılır."""
    if not text or not load():
        return text
    out = _DOUBLE_END.sub(r"\1", text)
    m = _STRAY_I.match(out)
    if m and known(m.group(2).lower()) and not known(("i" + m.group(2)).lower()):
        out = m.group(1) + m.group(2) + m.group(3)
    toks = out.split(" ")
    changed = False
    for i in range(len(toks) - 1):
        a, b = toks[i], toks[i + 1]
        if len(a) < 2 or a[-1] != "." or "." in a[:-1]:
            continue
        word = a[:-1].lstrip(_OPENERS).replace("\u2019", "'").lower()
        if word in _ABBREV or not known(word):     # (sayı, işaretli parça bilinen sözcük değildir)
            continue
        nxt = _EDGE.sub("", b).replace("\u2019", "'")
        if len(nxt) < 2 and nxt != "a":
            continue
        if not nxt or not nxt[0].islower() or nxt[0] in _SAME_SHAPE or not nxt.replace("'", "").isalpha():
            continue
        if not known(nxt.lower()):
            continue
        toks[i] = a[:-1]
        changed = True
    return " ".join(toks) if changed else out


_LOOKS_LIKE_I = frozenset("il")          # büyük "I" küçük "l" ya da "i" okunabilir ("is. l'm", "unusual. itis")


def _maybe_capital_i(word: str) -> bool:
    """Küçük "i"/"l" ile başlayan bu sözcük aslında büyük "I" ile başlıyor olabilir mi ("l'm", "lt", "itis", "is")?
    Dört harften uzun, kesme imsiz, bilinen sözcük ("looking", "like", "into") olduğu gibi okunmuştur."""
    return word[0] in _LOOKS_LIKE_I and (len(word) <= 3 or "'" in word or not known(word.lower()))


def stray_line_period(line: str, below: str, reader_only: bool = False) -> bool:
    """Satırın sonundaki TEK nokta fazladan mı okunmuş: alt satır cümleyi sürdürüyor mu?

    Satır okuyucu, kırpıntının sağ kenarına göre satırın sonuna nokta ekleyebiliyor. Örnek:
    altyazının ilk satırı "…and tonics. \"A fix to what." okundu, alt satır "ails you," he says."; birleşik
    yazı "…A fix to what. ails you…" Google'a iki cümle gibi gitti. tidy() bu noktayı atmıyor: ardındaki sözcüğün
    ("ails") bilinen sözcük olmasını istiyor, 31 bin sözcüklük listede yok. Satır sonunda ise kanıt daha güçlü:
    nokta tam da okuyucunun eklediği yerde ve alt satır küçük harfle başlıyor.

    Kural: satır bilinen bir sözcük + tek noktayla bitiyorsa (kısaltma, sayı, üç nokta değil) ve alt satır küçük
    harfle başlayan bir sözcükle başlıyorsa nokta fazladır. Alt satırın ilk harfi büyüğüyle aynı biçimdeyse (c, k,
    o, p, s, u, v, w, x, z) ya da sözcük büyük "I" ile başlıyor olabilirse ("l'm", "itis", "is"; bkz.
    _maybe_capital_i) dokunulmaz: orada nokta doğru, büyük harf yanlış okunmuş olabilir. Sözcük listesi yoksa
    False.

    reader_only: bu noktayı yalnızca satır okuyucu okudu, Windows aynı satırı noktasız okudu (bkz.
    screen_ocr._reader_dot). O zaman alt satırın ilk harfinin büyüğüyle aynı biçimde olması engel değildir: iki
    okuyucu anlaşamıyorsa nokta fazladır. Örnek (iki ayrı oturumda aynı iki
    altyazı): "…what's going on with that." / "old Mudtooth. He's got…" → "…anlamaya çalış. Eski Çamur Dişi. …";
    "…I swear, I don't." / "understand half of what he's talking about…" → "Yemin ederim, bilmiyorum. Ama
    bahsettiklerinin yarısını anlıyor…" (anlam ters döndü). "I" olabilecek sözcük kuralı yine geçerlidir."""
    if not load():
        return False
    line, below = line.rstrip(), below.lstrip()
    if len(line) < 3 or line[-1] != "." or line[-2] in ".!?" or not below:
        return False
    word = _EDGE.sub("", line[:-1].split()[-1]).replace("\u2019", "'").lower()
    if not word or word in _ABBREV or not known(word):       # (sayı, işaretli parça bilinen sözcük değildir)
        return False
    nxt = _EDGE.sub("", below.split()[0]).replace("\u2019", "'")
    if len(nxt) < 2 and nxt != "a":
        return False
    if not nxt[0].islower() or (nxt[0] in _SAME_SHAPE and not reader_only) or not nxt.replace("'", "").isalpha():
        return False
    return not _maybe_capital_i(nxt)


def pick_known(base: str, other: str) -> str:
    """Aynı yazının iki okunuşunu SÖZCÜK SÖZCÜK birleştirir: base'in bilinmeyen bir sözcüğünün yerinde
    other'da ona çok benzeyen BİLİNEN bir sözcük varsa o alınır; gerisi base olduğu gibi kalır.

    Örnek (Cass'in dükkânı; mavi kılıç altyazının üstünden geçiyor): aynı altyazı bir okumada "…are
    Jike nothing… looking for.", 1,2 sn sonra "…are like nothing… wooking for." okundu. İki okunuşun bilinmeyen
    sözcük sayısı eşit (1'e 1) olduğundan hiçbiri ötekinden "daha düzgün" sayılmıyor, gösterilen çeviri yanlış
    sözcükle kalıyordu; oysa ikisi birlikte doğru yazıyı veriyor. Aynı karede de: Windows "looking for." okurken
    model "Jooking for." okudu ve modelinki geçti.

    Yalnızca bire bir yer değiştiren sözcüklerde (dizilişte aynı yerde, boyları en çok bir harf farklı, harflerinin
    çoğu ortak): araya giren, düşen ya da bölünen sözcüklere dokunulmaz. Oyuna özgü adlar iki okunuşta da aynı
    durduğundan değişmez. Sözcüğün çevresindeki noktalama base'inki kalır. Liste yoksa base döner."""
    if not load() or not base or not other or base == other:
        return base
    a, b = base.split(), other.split()
    if not a or not b:
        return base

    def key(raw: str) -> str:
        toks = tokens(raw)
        return toks[0] if len(toks) == 1 else raw.lower()

    ka, kb = [key(w) for w in a], [key(w) for w in b]
    out = list(a)
    changed = False
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, ka, kb, autojunk=False).get_opcodes():
        if tag != "replace" or i2 - i1 != j2 - j1:
            continue
        for i, j in zip(range(i1, i2), range(j1, j2)):
            x, y = ka[i], kb[j]
            if len(tokens(a[i])) != 1 or len(tokens(b[j])) != 1:
                continue                               # sayı, simge ya da tireyle bitişik sözcükler
            if len(x) < 3 or known(x) or not known(y) or abs(len(x) - len(y)) > 1:
                continue                               # (iki harfli kırıntı: bölgenin kestiği sözcüğün başı olabilir)
            if difflib.SequenceMatcher(None, x, y, autojunk=False).ratio() < 0.6 \
                    and x.replace("rn", "m") != y.replace("rn", "m"):      # ("Hmrn" / "Hmm": bilinen karışıklık)
                continue
            lead, _core, trail = _RAW_WORD.match(a[i]).groups()
            core = _RAW_WORD.match(b[j]).group(2)
            if not core:
                continue
            out[i] = lead + core + trail
            changed = True
    return " ".join(out) if changed else base


def changed_words(new: str, old: str) -> bool:
    """İki yazı arasında, birbirinin bozuk okunuşu sayılamayacak kadar farklı bir sözcük değişimi var mı?

    "Increases FIRE damage" → "Increases SHOCK damage" ya da "Armor" → "Bulwark": ekrandaki yazı değişmiştir. "You're
    back" → "Youl ack", "Ellen" → "Allen": aynı yazının başka okunuşudur. Araya giren ya da düşen sözcükler ("Why?"
    → "Why? Why?") değişim sayılmaz. Sözlük gerektirmez (her dilde çalışır)."""
    return any(not _alike(old_part, new_part) for old_part, new_part in _replaced(new, old))


def _replaced(new: str, old: str) -> list[tuple[list[str], list[str]]]:
    """İki okunuşun birbirinin yerine geçen parçaları: [(eskideki sözcükler, yenideki sözcükler)]."""
    a, b = tokens(old), tokens(new)
    if not a or not b:
        return []
    return [(a[i1:i2], b[j1:j2])
            for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
            if tag == "replace"]


def _alike(old_part: list[str], new_part: list[str]) -> bool:
    """Yer değiştiren iki parça birbirinin bozuk okunuşu olabilir mi? Sözcüklerinden ikisi birbirine benziyorsa
    ("warh" / "warn", "ways" / "always") ya da birleşik hâllerinin harflerinin en az yarısı sırayla ortaksa
    ("I don't" / "I't")."""
    def ratio(x: str, y: str) -> float:
        return difflib.SequenceMatcher(None, x, y, autojunk=False).ratio()
    if any(ratio(x, y) >= 0.6 for x in old_part for y in new_part):
        return True
    return ratio("".join(old_part), "".join(new_part)) >= 0.5
