"""Satır okuyucu: yeri bilinen bir yazı satırını PP-OCRv4 tanıma modeliyle (onnxruntime, işlemcide) okur.

Windows OCR yazının yerini iyi buluyor ama Remnant 2'nin açıklamalarındaki kalın sayıları ("15%", "25%", "10")
hiç okumuyor ya da yanlış okuyor ("10" yerine "1"), karmaşık zemindeki altyazıda harf düşürüyor ("Y kn w?",
"Raveler"). Tanı kayıtlarındaki 250 satırda bu model sayıların hepsini doğru okudu.
Windows OCR satırın yerini ve ilk okunuşunu verir; yeni (çevrilecek) öbeklerin satırları buradan bir daha okunur.

Model: PaddleOCR PP-OCRv4 (ch_PP-OCRv4_rec, Apache-2.0; RapidOCR'ın ONNX çevirisi). Latin harfleri, rakam ve
noktalamayı okur; Kiril ve Türkçeye özgü harfler yoktur: yalnızca İngilizce ekran yazısında kullanılır.
onnxruntime programın paketleriyle kurulur; yoksa bu okuyucu devreye girmez.
"""
from __future__ import annotations

import difflib
import logging
import re
import time
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

MODEL_FILE = "satir_okuyucu.onnx"


def default_model_path() -> Path:
    return Path(__file__).resolve().parent / "veri" / MODEL_FILE


def auto_threads(cores: int | None = None) -> int:
    """Satır okuyucunun kullanacağı çekirdek sayısı (ayar 0 ise): mantıksal çekirdeklerin altıda biri, 2-4 arası.
    Ölçüm: 2 çekirdekle satır başına 17-33 ms sürüyor, beş satırlık bir açıklama kutusunda okumanın
    yarısından çoğu buna gidiyordu; 28 çekirdekli işlemcinin ise %80'i boştaydı."""
    import os
    cores = cores or os.cpu_count() or 4
    return max(2, min(4, cores // 6))


class LineReader:
    """Tek satırlık yazı görüntülerini okur. Aynı iş parçacığından kullanılmalı (ekran iş parçacığı)."""

    HEIGHT = 48          # modelin girdi yüksekliği
    MAX_WIDTH = 2560     # girdi eni sınırı (çok uzun satır sıkıştırılır)
    BATCH = 8

    def __init__(self, path: Path | None = None, threads: int = 2):
        self.path = Path(path) if path else default_model_path()
        self.threads = max(1, int(threads))
        self.session = None
        self.input_name = ""
        self.chars: list[str] = []
        self.error: str | None = None
        self._tried = False

    @property
    def available(self) -> bool:
        return self.session is not None

    def load(self) -> bool:
        """Modeli yükler (bir kez denenir). Olmazsa error dolar, okuyucu kullanılmaz."""
        if self._tried:
            return self.session is not None
        self._tried = True
        t0 = time.monotonic()
        try:
            import onnxruntime as ort
            data = self.path.read_bytes()          # dosya yolunda Türkçe harf olsa da okunur
            so = ort.SessionOptions()
            so.intra_op_num_threads = self.threads
            so.inter_op_num_threads = 1
            so.log_severity_level = 3
            try:   # boştayken işlemciyi döndürerek bekleme (oyuna yer kalsın)
                so.add_session_config_entry("session.intra_op.allow_spinning", "0")
            except Exception:
                pass
            session = ort.InferenceSession(data, so, providers=["CPUExecutionProvider"])
            chars = (session.get_modelmeta().custom_metadata_map or {}).get("character", "")
            if not chars:
                raise RuntimeError("modelde harf listesi yok")
            self.chars = ["", *chars.splitlines(), " "]
            self.input_name = session.get_inputs()[0].name
            self.session = session
            log.info("Satır okuyucu hazır: %s (%d harf, %d iş parçacığı, %.0f ms)", self.path.name, len(self.chars),
                     self.threads, (time.monotonic() - t0) * 1000)
            return True
        except Exception as exc:
            self.error = str(exc)
            log.warning("Satır okuyucu açılamadı (%s): yalnızca Windows OCR kullanılacak", exc)
            return False

    def _prep(self, crop: np.ndarray) -> np.ndarray | None:
        """Kırpıntı (y, x, 3|4; BGR sıralı) → modelin girdisi (3, 48, en), -1..1."""
        if crop is None or crop.ndim != 3 or crop.shape[0] < 4 or crop.shape[1] < 4:
            return None
        from PIL import Image
        ch, cw = crop.shape[:2]
        w = int(round(cw * self.HEIGHT / float(ch)))
        w = max(16, min(self.MAX_WIDTH, w))
        img = Image.fromarray(np.ascontiguousarray(crop[..., :3]))
        arr = np.asarray(img.resize((w, self.HEIGHT), Image.BILINEAR), dtype=np.float32)
        arr *= 1.0 / 127.5
        arr -= 1.0
        return arr.transpose(2, 0, 1)

    def read(self, crops: list[np.ndarray]) -> list[tuple[str, float]]:
        """Her kırpıntı için (yazı, güven 0-1). Okunamayan/bozuk kırpıntı için ("", 0.0)."""
        out: list[tuple[str, float]] = [("", 0.0)] * len(crops)
        if self.session is None or not crops:
            return out
        items = [(i, a) for i, a in ((i, self._prep(c)) for i, c in enumerate(crops)) if a is not None]
        items.sort(key=lambda it: it[1].shape[2])
        pos = 0
        while pos < len(items):
            group = [items[pos]]
            pos += 1
            # benzer endekiler birlikte: dolgu az olsun
            while pos < len(items) and len(group) < self.BATCH and items[pos][1].shape[2] <= 1.4 * group[0][1].shape[2]:
                group.append(items[pos])
                pos += 1
            width = max(a.shape[2] for _, a in group)
            batch = np.zeros((len(group), 3, self.HEIGHT, width), dtype=np.float32)
            for k, (_, a) in enumerate(group):
                batch[k, :, :, :a.shape[2]] = a
            preds = self.session.run(None, {self.input_name: batch})[0]
            for k, (i, a) in enumerate(group):
                steps = preds[k]
                if width > a.shape[2]:     # dolgunun üstündeki adımlar sayılmaz
                    steps = steps[:max(1, int(np.ceil(steps.shape[0] * a.shape[2] / float(width))))]
                out[i] = self._decode(steps)
        return out

    def _decode(self, steps: np.ndarray) -> tuple[str, float]:
        idx = steps.argmax(axis=1)
        prob = steps.max(axis=1)
        keep = idx != 0
        keep[1:] &= idx[1:] != idx[:-1]
        sel = idx[keep]
        if sel.size == 0:
            return "", 0.0
        n = len(self.chars)
        text = "".join(self.chars[i] if i < n else "" for i in sel)
        return text, float(prob[keep].mean())


# --- Windows OCR okunuşuyla birleştirme --------------------------------------------------------------------------

_SPACES = re.compile(r"\s+")
_NUMERIC = re.compile(r"^[(+\-]?\d[\d.,]*(?:%|[a-zA-Z]{1,3})?[.,;:)!?]*$")
_WORDISH = re.compile(r"^[\"'“‘(\[.…]*[^\W\d_]{2,}(?:['’-][^\W\d_]+)*[\"'”’)\].,!?;:…\-]*$", re.UNICODE)
_EDGE_OK = frozenset(("I", "a", "A"))
_SHORT_WORDS = frozenset((
    "a", "i", "an", "as", "at", "be", "by", "do", "go", "he", "if", "in", "is", "it", "me", "my", "no", "of", "on",
    "or", "so", "to", "up", "us", "we", "am", "oh", "ok"))
_STRIP = ".,!?;:'\"“”‘’()[]…"
_FANCY = {"—": "-", "–": "-", "’": "'", "‘": "'", "“": '"', "”": '"', "…": "."}
_TWO_DOTS = re.compile(r"(?<!\.)\.\.(?!\.)")


def _squash(text: str) -> tuple[str, list[int]]:
    """Boşluksuz yazı ve her harfinin asıl yazıdaki yeri."""
    chars, pos = [], []
    for i, ch in enumerate(text):
        if not ch.isspace():
            chars.append(ch)
            pos.append(i)
    return "".join(chars), pos


_TR_I = {"İ": "i", "ı": "i"}          # Windows OCR İngilizce yazıda da "İ"/"ı" verebiliyor ("FİRE", "whıch")


def _fold(text: str) -> str:
    """Küçük harfe çevirir ama uzunluğu değiştirmez ("İ".lower() iki harftir: dizinler kayardı)."""
    out = []
    for ch in text:
        low = _TR_I.get(ch) or ch.lower()
        out.append(low if len(low) == 1 else ch)
    return "".join(out)


def _edge_token_ok(tok: str) -> bool:
    """Windows'un okumadığı, satırın başında/sonunda modelin okuduğu parça gerçek yazı mı (sayı ya da sözcük)?
    Tek işaret, tek harf (kutunun kenarı, simge kırıntısı: "]", ".", "e") değildir. Başında nokta olan ("...you know
    me."in başı: model "..you" okur) ya da satır sonunda tireyle bölünen sözcük ("tale-" / "telling") de yazıdır."""
    return bool(_NUMERIC.match(tok) or _WORDISH.match(tok) or tok in _EDGE_OK)


def _solid(tok: str) -> bool:
    """Tam bir sözcük ya da sayı mı (sözcük kırıntısı "kn", "w?", "ta" değil)?"""
    core = tok.strip(_STRIP)
    if tok in ("-", "–", "—", "&", "/", "|", "+"):
        return True                            # iki yanı boşluklu ayraç ("Twitch - Not Connected")
    if not core:
        return False
    if _NUMERIC.match(tok):
        return True
    return core.isalpha() and (len(core) >= 3 or core.lower() in _SHORT_WORDS)


def _key_hint(key: str, word: str) -> bool:
    """Tuş ipucu mu: tek büyük harf/rakam ve ardından büyük harfle başlayan sözcük ("R Stats", "F QuickSlot")?
    Model ikisini bitişik okuyabiliyor ("RStats"). Bölünmüş sözcükte ("C ren", "H EA") ardı böyle değildir."""
    return (len(key) == 1 and (key.isupper() or key.isdigit()) and len(word) >= 3 and word[0].isupper()
            and word.isalpha() and any(ch.islower() for ch in word))


def _regular_case(tok: str) -> bool:
    """Sözcüğün harf boyu düzenli mi: hepsi büyük ("SHOCK"), hepsi küçük ya da yalnızca ilki büyük ("Steel")?"""
    letters = [ch for ch in tok if ch.isalpha()]
    if not letters:
        return False
    return all(ch.isupper() for ch in letters) or all(ch.islower() for ch in letters[1:])


def clean_reading(rec: str) -> str:
    """Modelin okunuşundan Latin dışı harfleri atar (model Çince de bilir; İngilizce yazıda onlar gürültüdür)."""
    return _SPACES.sub(" ", "".join(ch for ch in (rec or "") if ord(ch) < 0x250 or ch in _FANCY)).strip()


def merge_reading(win: str, rec: str) -> str:
    """Modelin okunuşu (harfleri güvenilir) ile Windows'un okunuşunu birleştirir.

    Harfler ve boşluklar modelden alınır. Model iki tam sözcüğü bitişik okuduysa ("Mist.Lasts15s.") Windows'un
    boşluğu eklenir; Windows'un hiç okumadığı sayı ("by" … "and" arasına "15%") ayrı sözcük olarak girer. Windows'un
    sözcük kırıntıları arasındaki boşluklar ("Y kn w?") alınmaz. Satırın başında/sonunda yalnızca modelin gördüğü tek
    işaretler (kutu kenarı, simge) atılır. Yalnızca harf boyu farkında Windows'un düzenli sözcüğü ("SHOCK") kalır."""
    win = _SPACES.sub(" ", (win or "").strip())
    rec = clean_reading(rec)
    if not rec:
        return win
    if not win:
        return rec
    wc, wpos = _squash(win)
    rc, rpos = _squash(rec)
    if not wc or not rc:
        return rec or win
    sm = difflib.SequenceMatcher(None, _fold(wc), _fold(rc), autojunk=False)
    blocks = [b for b in sm.get_matching_blocks() if b.size]
    if not blocks:
        return rec
    w2r: dict[int, int] = {}
    for b in blocks:
        for k in range(b.size):
            w2r[b.a + k] = b.b + k
    same = set(w2r)                            # iki okunuşta da aynı olan harfler (harf boyu dışında)
    opcodes = sm.get_opcodes()
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "replace" and i2 - i1 == j2 - j1:
            for k in range(i2 - i1):           # aynı uzunlukta farklı okunmuş parça ("sos" / "30s"): sırayla eşlenir
                w2r[i1 + k] = j1 + k
    out_chars = list(rc)
    # Windows sözcükleri (boşluksuz dizinle başlangıç-bitiş)
    wtok: list[tuple[int, int, str]] = []
    start = 0
    for k in range(1, len(wc) + 1):
        if k == len(wc) or wpos[k] - wpos[k - 1] > 1:
            wtok.append((start, k - 1, wc[start:k]))
            start = k
    tok_of = {}
    for t in wtok:
        for k in range(t[0], t[1] + 1):
            tok_of[k] = t
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "replace" and i2 - i1 == j2 - j1:
            for k in range(i2 - i1):
                if _FANCY.get(wc[i1 + k]) == rc[j1 + k]:
                    out_chars[j1 + k] = wc[i1 + k]
    space_before = {k for k in range(1, len(rc)) if rpos[k] - rpos[k - 1] > 1}
    for t_idx in range(1, len(wtok)):
        k = wtok[t_idx][0]                     # Windows'ta bu harften önce boşluk var
        left = next((w2r[j] for j in range(k - 1, -1, -1) if j in w2r), None)
        right = next((w2r[j] for j in range(k, len(wc)) if j in w2r), None)
        if left is None or right is None or right <= left:
            continue
        if (k - 1) not in w2r or k not in w2r:
            continue                           # boşluğun yanındaki harf modelde yok: yeri belirsiz
        run = rc[left + 1:right]
        if any(ch.isdigit() for ch in run):    # Windows'un okumadığı sayı: ayrı sözcük (iki yanında boşluk)
            # (soldaki rakamın devamıysa bitişik kalır: Windows "1", model "10" okuduysa "1 0" değil "10")
            joins = rc[left].isdigit() and (run[0].isdigit() or run[0] in ".,%")
            if not joins and (rc[left].isalnum() or rc[left] in ")]%"):
                space_before.add(left + 1)
            # Sayının ardından Windows'un okumadığı harfler de geliyorsa sağdaki parça bir sözcüğün ortasıdır:
            # Windows "by" … "d ACID", model "by 15% and ACID" okuyunca "an d" olmasın
            if rc[right].isalpha() and not run[-1].isalpha():
                space_before.add(right)
            continue
        if any(j in space_before for j in range(left + 1, right + 1)):
            continue                           # model orada zaten boşluk bırakmış
        if right == left + 1:
            lc, rch = rc[left], rc[right]
            decimal = lc in ".," and left > 0 and rc[left - 1].isdigit() and rch.isdigit()
            if (lc in ".?!,;:" and rch.isalnum() and not decimal) \
                    or (_solid(wtok[t_idx - 1][2]) and _solid(wtok[t_idx][2])) \
                    or _key_hint(wtok[t_idx - 1][2], wtok[t_idx][2]):
                space_before.add(right)
        elif not any(ch.isalnum() for ch in run):
            if rc[right].isalnum():            # yalnızca noktalama (". Lasts"): soldakine yapışır
                space_before.add(right)
    # Harf boyu: Windows'unki; yalnızca sözcüğün tamamı aynı okunduysa ("SHOCK" / "ShOCK"). Windows'un bozuk okuduğu
    # sözcüğün ("SOS" / "30s") harf boyu güvenilmez. Windows'un parçası modelin okuduğu daha uzun bir sözcüğün
    # içindeyse de alınmaz: Windows "unders Ad" okuduysa "Ad" bir sözcük değil, "understand"ın ortasıdır ("understAnd"
    # olmasın); "etOi T" → "it." ("iT." olmasın). Sözcük sınırları boşluklar belli olduktan sonra bilinir.
    starts = sorted({0} | space_before) + [len(rc)]
    whole = set()
    for t in wtok:
        if not all(k in same for k in range(t[0], t[1] + 1)):
            continue
        mine = {w2r[k] for k in range(t[0], t[1] + 1)}
        m0 = max(s for s in starts if s <= min(mine))
        m1 = min(s for s in starts if s > max(mine))
        if all(k in mine or not rc[k].isalnum() for k in range(m0, m1)):
            whole.add(t)
    for wi in same:
        ri = w2r[wi]
        a, b = wc[wi], rc[ri]
        if a == b or a == "ı" or tok_of[wi] not in whole or not _regular_case(tok_of[wi][2]):
            continue
        if a == "İ":
            # Windows küçük "i"yi de "İ" okuyabiliyor ("İn", "İgnite"): yalnızca büyük harfli sözcükte ("FİRE") "I"
            rest = [ch for ch in tok_of[wi][2] if ch.isalpha() and ch != "İ"]
            if not rest or not all(ch.isupper() for ch in rest):
                continue
            a = "I"
        out_chars[ri] = a
    pieces = []
    for k, ch in enumerate(out_chars):
        if k in space_before and pieces:
            pieces.append(" ")
        pieces.append(ch)
    tokens = "".join(pieces).split(" ")
    first, last = blocks[0].b, blocks[-1].b + blocks[-1].size - 1
    kept, at = [], 0
    for tok in tokens:
        s, e = at, at + len(tok) - 1
        at += len(tok)
        if not tok:
            continue
        if (e < first or s > last) and not _edge_token_ok(tok):
            continue
        kept.append(tok)
    text = " ".join(kept) if kept else win
    if "..." in win or "…" in win:             # model üç noktanın birini düşürebiliyor ("source..and")
        text = _TWO_DOTS.sub("...", text)
    elif text.endswith("..") and win.endswith(".") and not win.endswith(".."):
        text = text[:-1]                       # ya da sondaki tek noktayı çift okuyabiliyor ("for ya..")
    return text


_GLUE_SHORT = frozenset(("a", "to", "of", "in", "it", "is", "an", "at", "on", "we", "he", "my", "me", "be", "do",
                         "so", "no", "or", "if", "as", "by", "up", "us", "am"))
_GLUE_TOKEN = re.compile(r"^([\"'“‘(\[]*)([^\W\d_]+(?:['’][^\W\d_]+)*)([\"'”’)\].,!?;:…]*)$", re.UNICODE)
_GLUE_NUMBER = re.compile(r"^([\"'“‘(\[]*)([^\W\d_]{3,})(\d[\w%.,]*[\"'”’)\].,!?;:…]*)$", re.UNICODE)


def split_glued(text: str, known=None) -> str:
    """Modelin bitişik okuduğu iki sözcüğü ayırır: "Iadmit, I'm starting to takea shine" → "I admit, I'm starting to
    take a shine"; "Stacks3x." → "Stacks 3x." (kayıtlarda aynı altyazı bir okumada "I admit", ötekinde
    "Iadmit" okunuyor). Çok tutucudur, çünkü oyuna özgü adlar da bilinmeyen sözcüktür ("Mudtooth" bölünmez):
      - sözcük bilinen bir sözcük değilse ve TEK bir biçimde "kısa işlev sözcüğü + bilinen sözcük" ("ofwhat"),
        "I + bilinen sözcük" ("Iadmit") ya da "bilinen sözcük + a" ("takea") olarak bölünüyorsa;
      - büyük harfle başlayan sözcük yalnızca "I…" biçiminde bölünür (ad olabilir: "Aton" bölünmez);
      - bilinen sözcüğe yapışmış sayı ayrılır ("Stacks3x").
    known: sözcük → bilinen İngilizce sözcük mü (sozcukler.known); yoksa yazı olduğu gibi döner."""
    if known is None or not text:
        return text
    out = []
    for tok in text.split(" "):
        m = _GLUE_NUMBER.match(tok)
        if m and known(m.group(2).lower()):
            out.append(f"{m.group(1)}{m.group(2)} {m.group(3)}")
            continue
        m = _GLUE_TOKEN.match(tok)
        word = m.group(2) if m else ""
        if len(word) < 3 or "'" in word or "’" in word or known(word.lower()):
            out.append(tok)
            continue
        options = []
        if word[0] == "I" and word[1:].islower() and len(word) >= 4 and known(word[1:]):
            options.append(("I", word[1:]))
        if not word[0].isupper():
            for cut in (1, 2):
                left, right = word[:cut].lower(), word[cut:]
                if left in _GLUE_SHORT and len(right) >= 3 and known(right.lower()):
                    options.append((word[:cut], right))
            if word[-1] == "a" and len(word) >= 4 and known(word[:-1].lower()):
                options.append((word[:-1], "a"))
        if len(options) == 1:
            out.append(f"{m.group(1)}{options[0][0]} {options[0][1]}{m.group(3)}")
        else:
            out.append(tok)
    return " ".join(out)


X_BAND = 0.72      # küçük harf bandının boyu ≈ bu × yazı boyu (226 düzgün satırda ortanca 0,720; %10-%90: 0,706-0,727)
X_BAND_TOP = 0.28  # bandın üstü, satır kutusunun üstünden bu × yazı boyu aşağıda


def ink_band(low: np.ndarray, mid: int) -> tuple[int, int] | None:
    """Yazı satırının küçük harf bandı (x yüksekliği): (üst, alt) satır dizinleri; ölçülemiyorsa None.

    low: satırın yatay uzanımı boyunca, üstünde ve altında birer satır payıyla, en koyu renk kanalı (y, x);
    mid: yazının ortasından geçen satırın dizini (bulucunun çekirdeğinin ortası). Küçük harf bandında her harfin
    mürekkebi vardır: satır başına mürekkep yoğunluğu en yüksektir; bandın üstünde (yalnız büyük ve uzun harfler) ve
    altında (aşağı uzanan harfler) belirgin düşer. Bandın boyu yazı boyunun X_BAND katıdır: Windows'un yazı boyu
    güvenilmez olduğunda (bozuk okunmuş satırda şişkin gelir) yazı boyu görüntüden böyle ölçülür."""
    h, w = low.shape
    if w < 24 or h < 6 or not 2 <= mid < h - 2:
        return None
    centre = low[mid - 2:mid + 3]
    top = float(np.percentile(centre, 92))
    floor = float(np.percentile(centre, 30))
    if top - floor < 40:
        return None                            # yazı zeminden ayırt edilemiyor
    dens = (low >= floor + 0.55 * (top - floor)).mean(axis=1)
    peak = float(dens[mid - 2:mid + 3].max())
    if peak <= 0.02:
        return None
    cut = 0.35 * peak
    a = b = mid
    while a > 0 and dens[a - 1] >= cut:
        a -= 1
    while b < h - 1 and dens[b + 1] >= cut:
        b += 1
    if a == 0 or b == h - 1:
        return None                            # bant payın kenarına dayandı: parlak zemin, ölçü güvenilmez
    return a, b + 1


def _plain(text: str) -> str:
    return re.sub(r"[^0-9a-z]+", "", (text or "").lower())


EXTEND_MIN_CONF = 0.93     # satırın Windows'un okumadığı kısmı da modelden alınacaksa güven en az bu kadar olmalı
_WORD_SPLIT = re.compile(r"[\s\u2014\u2013\-/]+")


def extends_reading(win: str, rec: str, known=None) -> bool:
    """Windows satırın yalnızca bir parçasını okumuş, model aynı satırın tamamını (o parça içinde) okumuş mu?

    Örnek (parlak zemindeki iki satırlı altyazı): Windows ikinci satırdan yalnızca
    "unders Ad half of what" ve "than half." parçalarını okudu; model, yanındaki yazıya kadar uzatılan kırpıntıdan
    satırın tamamını doğru okudu ("understand half of what he's talking about though-more than half.", güven 0,988).
    İki okunuş birbirine "benzemediği" için (biri ötekinin üç katı) modelinki reddediliyor, satırın gerisi çeviriye
    hiç gitmiyordu. Benzerlik yerine şuna bakılır: Windows'un harflerinin çoğu (≥ %80) modelin okunuşunda sırayla ve
    bir arada (araya az harf girerek) geçiyor mu?

    Modelin fazladan okuduğu kısım gerçek yazı olmalı: known (sözcük → bilinen bir İngilizce sözcük mü; bkz.
    sozcukler.known) verilmişse o kısımdaki sözcüklerin çoğu bilinen sözcük olmalıdır. known yoksa (liste yok ya da
    kapalı) bu kural hiç uygulanmaz."""
    if known is None:
        return False
    rec = clean_reading(rec)
    a, b = _plain(win), _plain(rec)
    if len(a) < 4 or len(b) < len(a) + 4:
        return False
    blocks = [m for m in difflib.SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks() if m.size]
    if not blocks:
        return False
    matched = sum(m.size for m in blocks)
    first, last = blocks[0].b, blocks[-1].b + blocks[-1].size - 1
    if matched < 0.8 * len(a) or matched < 0.7 * (last - first + 1):
        return False
    extra = bad = at = 0
    for raw in _WORD_SPLIT.split(rec):
        size = len(_plain(raw))
        start, at = at, at + size
        if not size or (start >= first and at - 1 <= last):
            continue                           # Windows'un da okuduğu kısım
        word = raw.strip(_STRIP + "…").replace("’", "'").lower()
        if not word or not word.replace("'", "").isalpha():
            continue                           # sayı ("15%"): ne bilinen ne bilinmeyen
        extra += 1
        bad += not known(word)
    return extra >= 1 and bad <= (extra >= 4) + extra // 14        # (oyuna özgü bir ad olabilir: "Yaesha")


def accept_reading(win: str, rec: str, conf: float, win_ok: bool, min_conf: float = 0.88, known=None) -> bool:
    """Modelin okunuşu Windows'unkinin yerine geçsin mi? Güven yüksek olmalı; okunuş Windows'unkine benzemeli
    (aynı satır okunmuş olmalı) ya da Windows'unki zaten bozuk olmalı (win_ok False). Benzemiyorsa ama Windows'unki
    modelinkinin bir parçasıysa (satırın gerisini Windows okumamış) da geçer (bkz. extends_reading)."""
    rec = clean_reading(rec)
    if conf < min_conf or len(_plain(rec)) < 2:
        return False
    a, b = _plain(win), _plain(rec)
    if not a:
        return conf >= 0.92
    sim = difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()
    if sim >= 0.55:
        return True
    if not win_ok and conf >= 0.92 and len(b) >= 0.6 * len(a):
        return True
    return conf >= EXTEND_MIN_CONF and extends_reading(win, rec, known)


_SENTENCE_STOP = re.compile(r"[.!?…][\"'”’)\]]*\s+")
ECHO_MIN_WORDS = 3      # cümlenin sonundan sonra gelen yankı en az bu kadar sözcük
ECHO_MIN_LETTERS = 12   # ... ve bu kadar harf


def drop_echo_tail(text: str) -> str:
    """Öbeğin sonuna yapışmış YANKIYI atar: son cümle bittikten sonra gelen, kendisi bir cümle bitirmeyen ve
    öbeğin daha önceki yazısının olduğu gibi yinelenmesi olan parça.

    Örnek: "But the crystals he sells are like nothing Ive ever seen-might be just what you're
    looking for. *might be just What you're" okundu (Windows, birinci satırın sağ yarısını bir satır aşağıda bir kez
    daha verdi); çevirisi de "… *sadece olduğun şey olabilir" diye 3,5 saniye ekranda kaldı. Koşullar dar tutuldu:
    yinelenen parça en az ECHO_MIN_WORDS sözcük ve ECHO_MIN_LETTERS harf, harfleri önceki yazıda KESİNTİSİZ geçiyor,
    kendisi nokta/soru/ünlemle bitmiyor ve ondan önce biten bir cümle var. ("…what you're looking for. I know what
    you're looking for." bir yankı değildir: cümle biter.)"""
    text = text or ""
    stops = list(_SENTENCE_STOP.finditer(text))
    if not stops:
        return text
    cut = stops[-1].end()
    head, tail = text[:cut], text[cut:].strip()
    if not tail or tail[-1] in ".!?…\"'”’)]" or len(tail.split()) < ECHO_MIN_WORDS:
        return text
    a = _plain(tail)
    if len(a) < ECHO_MIN_LETTERS or a not in _plain(head):
        return text
    return head.rstrip()


# --- satırın kırpılacağı yer ------------------------------------------------------------------------------------

def ink_extent(low: np.ndarray, x0: int, x1: int, core: float, max_left: float = 6.0, max_right: float = 45.0,
               gap: float = 1.0, inner: tuple[int, int] | None = None) -> tuple[int, int]:
    """Satırın kutusunu, hemen yanında devam eden yazıya (mürekkebe) kadar sağa ve sola uzatır.

    low: satır şeridinin en koyu renk kanalı (y, x), tam çözünürlükte; inner: şeridin içinde satırın kendi
    satırları (üstünde ve altında pay varsa); x0-x1: Windows'un verdiği kutu. Windows satırın başındaki/sonundaki
    kalın sayıyı ("15%. Lasts 20s" → ". Lasts 20s"), ilk harfi ("You know" → "ou know") ya da son sözcükleri
    okumadıysa kutu kısa kalır. Yazı rengindeki pikseller bir sözcük boşluğundan (gap × yazı boyu) geniş ara
    vermeden sürüyorsa kutu oraya kadar uzar (en çok max_left / max_right × yazı boyu). Satırın üstüne ve altına
    taşan dik çizgide (kutu kenarı) durur."""
    h, w = low.shape
    x0, x1 = max(0, int(x0)), min(w, int(x1))
    r0, r1 = (0, h) if inner is None else (max(0, int(inner[0])), min(h, int(inner[1])))
    if r1 - r0 < 2 or x1 - x0 < 2 or core <= 0:
        return x0, x1
    body = low[r0:r1]
    inside = body[:, x0:x1]
    # Yazının açıklığı kutunun en açık piksellerinden değil (kalın beyaz sayı), geneline yakın yerden alınır: gri
    # açıklama yazısı da "mürekkep" sayılsın ("by 200%." satırının sonundaki gri "All" kaçıyordu)
    top = float(np.percentile(inside, 92))
    floor = float(np.percentile(inside, 30))
    if top - floor < 40:
        return x0, x1                          # yazı zeminden ayırt edilemiyor
    limit = floor + 0.55 * (top - floor)
    min_px = max(2, int(0.12 * core))
    step = max(1, int(gap * core))
    right_lim = min(w, x1 + int(max_right * core))
    left_lim = max(0, x0 - int(max_left * core))

    def columns(a: int, b: int) -> tuple[np.ndarray, np.ndarray]:
        cols = (body[:, a:b] >= limit).sum(axis=0) >= min_px
        if r0 >= 2 and h - r1 >= 2:            # üstte ve altta da parlak: dik çizgi (kutu kenarı), yazı değil
            above = (low[:r0, a:b] >= limit).mean(axis=0) >= 0.6
            below = (low[r1:, a:b] >= limit).mean(axis=0) >= 0.6
            edge = above & below
            if edge.any():
                cols = cols & ~edge
                return cols, edge
        return cols, np.zeros(cols.shape, bool)

    def grow(cols: np.ndarray, edge: np.ndarray) -> int:
        """cols: kutunun kenarından dışarı doğru sütunlarda yazı pikseli var mı; dönen: kaç sütun uzanır."""
        stops = np.flatnonzero(edge)
        n = int(stops[0]) if stops.size else cols.size
        reach, k = 0, 0
        while k < n:
            hits = np.flatnonzero(cols[k:min(n, k + step)])
            if hits.size == 0:
                break
            k += int(hits[-1]) + 1
            reach = k
        return reach
    cols_r, edge_r = columns(x1, right_lim)
    cols_l, edge_l = columns(left_lim, x0)
    return x0 - grow(cols_l[::-1], edge_l[::-1]), x1 + grow(cols_r, edge_r)
