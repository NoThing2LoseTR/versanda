"""Çevrim dışı çeviri: NLLB-200 (distilled 600M) modeli CTranslate2 ile bilgisayarda çalışır; internet gerekmez.

Amaç: internet olmayınca da çeviri yapılsın; çevrim içi ve çevrim dışı ayrı ayrı denenebilsin.
Model bir kez indirilir (~650 MB, modeller klasörüne). CTranslate2 ve tokenizers programın paketleriyle kurulur.

Model: Meta "No Language Left Behind" NLLB-200 distilled 600M (CC-BY-NC 4.0: ticari olmayan kullanım), CTranslate2
biçimine çevrilmiş hâli. 200 dili tek modelle çevirir; kalitesi Google'ın altındadır (özellikle oyun terimlerinde).
NVIDIA kartta ekran kartında (~1 GB bellek), yoksa işlemcide çalışır.

Kaynak yazı cümlelere bölünür (model cümle cümle eğitilmiştir), her cümle "<kaynak dil> parçalar </s>" biçiminde
verilir, çözücü hedef dil belirteciyle başlatılır. Tamamı büyük harfli sözcükler ("FIRE", "CONSUMABLES") küçültülerek
verilir: model büyük harfli yazıyı kötü çevirir.
"""
from __future__ import annotations

import collections
import logging
import os
import re
import site
import sys
import threading
import time
from pathlib import Path

from . import langs

log = logging.getLogger(__name__)

# İndirilecek model depoları (sırayla denenir). İlk ikisi aynı modelin aynı çevrimi; üçüncüsü OpenNMT'nin kendi
# yayımladığı, daha büyük (1,4 GB) ve daha iyi çeviren 1.3B modeli: öncekiler kaldırılmışsa kullanılır.
REPOS = (
    "JustFrederik/nllb-200-distilled-600M-ct2-int8",
    "skywood/nllb-200-distilled-600M-ct2-int8",
    "OpenNMT/nllb-200-distilled-1.3B-ct2-int8",
)
PATTERNS = ["model.bin", "config.json", "shared_vocabulary.json", "shared_vocabulary.txt", "tokenizer.json"]
SMALL_PATTERNS = [name for name in PATTERNS if name != "model.bin"]
MODEL_MIN_BYTES = 100 * 1024 * 1024          # model.bin bundan küçükse indirme yarım kalmıştır
APPROX_BYTES = 645 * 1024 * 1024             # ilerleme yüzdesi için (600M modelin yaklaşık boyutu)
RETRY_S = 300.0                              # indirme/yükleme olmadıysa en erken bu kadar sonra yeniden denenir

STATE_NONE, STATE_DOWNLOADING, STATE_LOADING, STATE_READY, STATE_ERROR = "yok", "indiriliyor", "yükleniyor", \
    "hazır", "hata"

MAX_PIECES = 200          # bir cümlede modele verilecek en çok parça
MAX_GROUP = 24            # aynı anda gelen isteklerden tek seferde modele verilecek en çok cümle
SENTENCE_CACHE = 3000  # bellekte tutulan çevrilmiş cümle sayısı (bkz. _translate)
SHORT_PIECES = 12      # en çok bu kadar parçalı cümle "kısa"dır (başlık, etiket): kısalar ayrı partide ve önce çevrilir
LONG_WAIT_S = 1.5      # sıradaki uzun cümle bu kadar beklediyse kısalar artık öne geçmez
GATHER_S = 0.008       # boştaki modele gelen ilk istek, aynı anda gelenleri bu kadar bekler
SELF_TEST = ("Hello, how are you?", "en", "tr")

_SPACES = re.compile(r"\s+")
_SENTENCE_END = re.compile(r"(?<=[.!?…])([\"”’')\]]*)\s+(?=[^\s])")
_NUM = re.compile(r"\d+(?:[.,]\d+)*")
_WORD_SPLIT = re.compile(r"(\s+)")
_ABBREV = frozenset(("mr.", "mrs.", "ms.", "dr.", "vs.", "etc.", "e.g.", "i.e.", "no.", "st.", "lt.", "sgt.", "cpl.",
                     "pvt.", "capt.", "col.", "gen.", "approx.", "min.", "max.", "lvl."))


class LocalError(Exception):
    """Çevrim dışı çeviri yapılamadı (model yok, dil desteklenmiyor…)."""


def shared_model_dir() -> Path | None:
    """Bütün kurulumların ortak model klasörü: ProgramData\\OyunCevirmeni\\modeller (Windows dışında,
    PROGRAMDATA da yoksa None)."""
    root = os.environ.get("PROGRAMDATA") or (r"C:\ProgramData" if os.name == "nt" else "")
    return Path(root) / "OyunCevirmeni" / "modeller" if root else None


def _has_models(path: Path) -> bool:
    try:
        return any(p.is_dir() and p.name.startswith("models--") for p in path.iterdir())
    except OSError:
        return False


def model_search_dirs() -> list[Path]:
    """Hazır model aranan klasörler: programın kendi "modeller" klasörü (yolunda yalnız ASCII harf varsa:
    CTranslate2, Windows'ta Türkçe karakterli yolları açamayabiliyor) ve ortak klasör."""
    app_dir = Path(__file__).resolve().parent.parent
    dirs = [app_dir / "modeller"] if str(app_dir).isascii() else []
    shared = shared_model_dir()
    if shared is not None and shared not in dirs:
        dirs.append(shared)
    return dirs or [app_dir / "modeller"]


def model_cache_dir() -> str:
    """Modellerin indirileceği klasör: ortak klasör (bkz. shared_model_dir). Programın kendi "modeller" klasöründe
    zaten model varsa (eski kurulum, kur.bat'ın yandaki kurulumdan kopyaladığı model) orası kullanılmaya devam eder.

    Model program klasörüne inerse: program
    yeni bir klasöre kurulunca 650 MB'lık model ilk açılışta yeniden iner. Ortak klasördeki model her kurulumdan
    bulunur (bkz. model_search_dirs); yeni klasöre kurmak, sürüm değiştirmek yeniden indirtmez."""
    app_dir = Path(__file__).resolve().parent.parent
    own, shared = app_dir / "modeller", shared_model_dir()
    plain = str(app_dir).isascii()
    path = own if shared is None or (plain and _has_models(own)) else shared
    try:
        path.mkdir(parents=True, exist_ok=True)
    except Exception:
        if path is shared and plain:              # ortak klasör açılamadı (izin yok): programın kendi klasörü
            path = own
            try:
                path.mkdir(parents=True, exist_ok=True)
            except Exception:
                pass
    return str(path)


def add_nvidia_dll_dirs() -> list[str]:
    """pip ile kurulan nvidia-cublas / nvidia-cudnn DLL klasörlerini arama yoluna ekler."""
    if sys.platform != "win32":
        return []
    bases: set[str] = set()
    try:
        bases.update(site.getsitepackages())
    except Exception:
        pass
    try:
        bases.add(site.getusersitepackages())
    except Exception:
        pass
    bases.add(str(Path(sys.prefix) / "Lib" / "site-packages"))
    added: list[str] = []
    for base in bases:
        nv = Path(base) / "nvidia"
        if not nv.is_dir():
            continue
        for sub in nv.iterdir():
            bin_dir = sub / "bin"
            if bin_dir.is_dir():
                path = str(bin_dir)
                try:
                    os.add_dll_directory(path)
                except Exception:
                    pass
                os.environ["PATH"] = path + os.pathsep + os.environ.get("PATH", "")
                added.append(path)
    return added


def _quiet_tqdm():
    """İndirme ilerleme çubuğunu susturan sınıf (konsol yokken yazmaya çalışmasın); tqdm yoksa None."""
    try:
        from tqdm.auto import tqdm

        class Quiet(tqdm):
            def __init__(self, *args, **kwargs):
                kwargs["disable"] = True
                super().__init__(*args, **kwargs)
        return Quiet
    except Exception:
        return None


def short_error(exc, limit: int = 140) -> str:
    """Hata yazısının ilk satırı (indirme hataları paragraf paragraf olabiliyor)."""
    lines = [ln.strip() for ln in str(exc).splitlines() if ln.strip()]
    text = lines[0] if lines else type(exc).__name__
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def tr_upper(text: str) -> str:
    return text.replace("i", "İ").replace("ı", "I").upper()


def tr_lower(text: str) -> str:
    return text.replace("İ", "i").replace("I", "ı").lower()


def split_sentences(text: str, limit: int = 400) -> list[str]:
    """Yazıyı cümlelere böler; kısaltmanın ("vs.", "No.") ardından bölmez; çok kısa parçaları öncekine katar."""
    text = _SPACES.sub(" ", (text or "").replace("\n", " ")).strip()
    if not text:
        return []
    raw, start = [], 0
    for m in _SENTENCE_END.finditer(text):
        piece = text[start:m.start()]
        last = piece.split()[-1].lower() if piece.split() else ""
        if last in _ABBREV or (len(last) == 2 and last[0].isalpha() and last[1] == "."):
            continue                              # kısaltma ya da baş harf ("J. Smith"): cümle bitmedi
        raw.append(piece + m.group(1))            # (kapanan tırnak/parantez cümlesiyle kalır: '"Run!"')
        start = m.end()
    raw.append(text[start:])
    out: list[str] = []
    for piece in (p.strip() for p in raw):
        if not piece:
            continue
        if out and (len(piece) < 12 or len(out[-1]) < 12) and len(out[-1]) + len(piece) < limit:
            out[-1] = out[-1] + " " + piece       # "Hm. Okay." gibi kırıntılar tek başına kötü çevrilir
        else:
            out.append(piece)
    return out


def soften_caps(text: str, lang: str = "en") -> tuple[str, bool]:
    """Tamamı büyük harfli sözcükleri küçültür ("Increases FIRE damage" → "Increases fire damage"); model büyük
    harfli yazıyı kötü çevirir. Üç harfe kadar olanlar (tuş ve kısaltma: "SPC", "RMB", "HP", "XP") olduğu gibi
    kalır; yazının tamamı büyük harfli ve birkaç sözcükse ("NEW GAME") kısa sözcükler de küçülür. Dönen ikinci
    değer: yazının tamamı büyük harfliydi (çevirisi de büyük harfe çevrilir)."""
    lower = tr_lower if lang == "tr" else str.lower
    letters = [ch for ch in text if ch.isalpha()]
    whole = len(letters) >= 2 and all(ch.isupper() for ch in letters)
    parts = _WORD_SPLIT.split(text)
    multi = sum(1 for tok in parts if any(ch.isalpha() for ch in tok)) >= 2
    for i, tok in enumerate(parts):
        core = [ch for ch in tok if ch.isalpha()]
        if core and all(ch.isupper() for ch in core) and (len(core) >= 4 or (whole and multi)):
            parts[i] = lower(tok)
    out = "".join(parts)
    if whole and out != text:
        for i, ch in enumerate(out):              # cümle gibi: ilk harf büyük
            if ch.isalpha():
                out = out[:i] + (tr_upper(ch) if lang == "tr" else ch.upper()) + out[i + 1:]
                break
    return out, whole


def detokenize(pieces: list[str]) -> str:
    """SentencePiece parçalarını yazıya çevirir; dil belirteçleri ve özel belirteçler atılır."""
    keep = [p for p in pieces if p not in ("</s>", "<s>", "<pad>", "<unk>") and not _is_lang_token(p)]
    return _SPACES.sub(" ", "".join(keep).replace("▁", " ")).strip()


def _is_lang_token(piece: str) -> bool:
    return len(piece) == 8 and piece[3] == "_" and piece[:3].isalpha() and piece[4:].isalpha()


def numbers_kept(source: str, output: str) -> float:
    """Kaynaktaki sayıların ne kadarı çeviride de var (0-1; kaynakta sayı yoksa 1)."""
    src = _NUM.findall(source)
    if not src:
        return 1.0
    out = [n.replace(",", ".") for n in _NUM.findall(output)]
    hit = 0
    for n in src:
        n = n.replace(",", ".")
        if n in out:
            out.remove(n)
            hit += 1
    return hit / len(src)


def model_complete(path: Path, weights: bool = True) -> bool:
    """Klasörde çalışır bir model var mı. weights=False: model.bin dışındaki (küçük) dosyalara bakılır."""
    try:
        if weights and (path / "model.bin").stat().st_size < MODEL_MIN_BYTES:
            return False
        return ((path / "tokenizer.json").is_file() and (path / "config.json").is_file()
                and ((path / "shared_vocabulary.json").is_file() or (path / "shared_vocabulary.txt").is_file()))
    except OSError:
        return False


def auto_threads(cores: int | None = None) -> int:
    """İşlemcide çalışırken kullanılacak çekirdek sayısı: mantıksal çekirdeklerin dörtte biri, 2-6 arası. Oyun da
    aynı işlemciyi kullanıyor; çeviri kısa süreli iştir ama oyunun çekirdeklerini elinden almamalı."""
    cores = cores or os.cpu_count() or 4
    return max(2, min(6, cores // 4))


class _Job:
    """Modelin sırasını bekleyen bir çeviri isteği (bkz. LocalTranslator._grouped)."""
    __slots__ = ("batch", "err", "event", "finished", "key", "out", "t")

    def __init__(self, batch: list[list[str]], key: tuple):
        self.batch, self.key = batch, key
        self.t = time.monotonic()
        self.event = threading.Event()
        self.out: list[list[str]] | None = None
        self.err: BaseException | None = None
        self.finished = False


class LocalTranslator:
    """Bilgisayarda çalışan çeviri modeli. translate() her iş parçacığından çağrılabilir."""

    def __init__(self, cfg, on_status=None, cache_dir: str | None = None):
        self.cfg = cfg
        self.on_status = on_status or (lambda text, level="info": None)
        self._cache_dir = cache_dir
        self.state = STATE_NONE
        self.error: str | None = None
        self.device: str | None = None
        self.compute_type: str | None = None
        self.model_name: str | None = None
        self.progress = 0.0                      # indirme ilerlemesi (0-1)
        self.self_test: tuple[str, float] | None = None   # (deneme çevirisi, ms)
        self._translator = None
        self._tokenizer = None
        self._lang_tokens: set[str] = set()
        self._lock = threading.RLock()
        self._tok_lock = threading.Lock()        # tokenizer aynı anda tek iş parçacığından kullanılır
        self._thread: threading.Thread | None = None
        self._failed_at: float | None = None     # son başarısız indirme/yükleme (hemen yeniden denenmesin)
        self.threads = 0                         # işlemcide kullanılan çekirdek sayısı (yüklenince)
        self._q_lock = threading.Lock()          # aynı anda gelen istekler tek partide çevrilir (bkz. _grouped)
        self._q: list[_Job] = []
        self._q_busy = False
        self.groups = 0                          # modele verilen parti sayısı
        self.grouped = 0                         # bunlardaki istek sayısı
        self._sent_lock = threading.Lock()
        self._sent: collections.OrderedDict = collections.OrderedDict()   # (kaynak, hedef, cümle) → çevirisi
        self.sent_hits = 0                       # önbellekten gelen cümle sayısı
        self.sent_new = 0                        # modelin çevirdiği cümle sayısı

    # --- durum ----------------------------------------------------------------------------------
    @property
    def ready(self) -> bool:
        return self._translator is not None

    def _set_state(self, state: str, text: str, level: str = "info") -> None:
        self.state = state
        self._failed_at = time.monotonic() if state == STATE_ERROR else None
        log.info("[yerel çeviri] %s", text)
        try:
            self.on_status(text, level)
        except Exception:
            log.debug("Durum bildirilemedi", exc_info=True)

    def describe(self) -> str:
        """Tek satırlık durum (ayarlar penceresi ve performans raporu için)."""
        if self.ready:
            if self.device == "cuda":
                where = f"ekran kartı ({self.compute_type})"
            else:
                where = f"işlemci ({self.compute_type}, {self.threads} çekirdek)"
            return f"hazır · {self.model_name or 'model'} · {where}"
        if self.state == STATE_DOWNLOADING:
            pct = int(self.progress * 100)
            return f"indiriliyor %{pct}" if pct > 0 else "indiriliyor"
        if self.state == STATE_LOADING:
            return "yükleniyor"
        if self.state == STATE_ERROR:
            return f"hazırlanamadı: {self.error}"
        return "indirildi, yüklenmedi" if self.model_dir() is not None else "indirilmedi"

    # --- model dosyaları --------------------------------------------------------------------------
    def cache_dir(self) -> Path:
        if self._cache_dir:
            return Path(self._cache_dir)
        return Path(model_cache_dir())

    def repos(self) -> list[str]:
        custom = str(self.cfg.get("translator.local_repo") or "").strip()
        return ([custom] if custom else []) + [r for r in REPOS if r != custom]

    def model_dir(self) -> Path | None:
        """Bilgisayarda hazır duran model klasörü (internete bakılmaz); yoksa None."""
        custom = str(self.cfg.get("translator.local_model_dir") or "").strip()
        if custom:
            path = Path(custom)
            return path if model_complete(path) else None
        bases = [self.cache_dir()]
        if not self._cache_dir:                   # ortak klasöre ve programın kendi klasörüne de bakılır
            bases += [p for p in model_search_dirs() if p not in bases]
        for base in bases:
            for repo in self.repos():
                snaps = base / ("models--" + repo.replace("/", "--")) / "snapshots"
                try:
                    found = sorted((p for p in snaps.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime,
                                   reverse=True)
                except OSError:
                    continue
                for path in found:
                    if model_complete(path):
                        return path
        return None

    def _watch_progress(self, repo: str, stop: threading.Event) -> None:
        """İndirilen baytları sayar. Dosyalar önce "blobs" altına iner; Windows'ta bağlantı (symlink) kurulamıyorsa
        bitince "snapshots" altına taşınır: ikisi de sayılır, bağlantılar sayılmaz."""
        folder = self.cache_dir() / ("models--" + repo.replace("/", "--"))
        approx = APPROX_BYTES * (2.2 if "1.3B" in repo else 1.0)
        last = -1
        while not stop.wait(1.5):
            total = 0
            try:
                for root, _dirs, files in os.walk(folder):
                    for name in files:
                        full = os.path.join(root, name)
                        try:
                            if not os.path.islink(full):
                                total += os.path.getsize(full)
                        except OSError:
                            pass
            except OSError:
                pass
            self.progress = max(self.progress, min(0.99, total / approx))
            pct = int(self.progress * 100)
            if pct != last and pct % 5 == 0:
                last = pct
                try:
                    self.on_status(f"Çevrim dışı çeviri modeli indiriliyor: %{pct}", "warn")
                except Exception:
                    pass

    def download(self) -> Path:
        """Modeli indirir (zaten varsa dokunmaz). Olmazsa LocalError."""
        existing = self.model_dir()
        if existing is not None:
            return existing
        os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
        os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
        try:
            from huggingface_hub import snapshot_download
        except Exception as exc:
            raise LocalError(f"huggingface_hub yüklenemedi: {short_error(exc)}") from exc
        last: Exception | None = None
        quiet = _quiet_tqdm()
        extra = {"tqdm_class": quiet} if quiet is not None else {}
        self.progress = 0.0
        self._set_state(STATE_DOWNLOADING, "Çevrim dışı çeviri modeli indiriliyor (~650 MB, bir kez). İlerleme: "
                                           "Ayarlar → Bilgisayar → Durum", "warn")
        for repo in self.repos():
            cache = str(self.cache_dir())
            try:
                # Önce küçük dosyalar: depoda tokenizer.json yoksa 620 MB'lık model boşuna indirilmesin
                path = Path(snapshot_download(repo, cache_dir=cache, allow_patterns=SMALL_PATTERNS, **extra))
                if not model_complete(path, weights=False):
                    last = LocalError(f"{repo}: depoda gerekli dosyalar yok")
                    log.warning("Çevrim dışı çeviri modeli: %s deposunda gerekli dosyalar yok, sıradaki denenecek", repo)
                    continue
            except Exception as exc:  # ağ yok, depo kaldırılmış…
                last = exc
                log.warning("Çevrim dışı çeviri modeli indirilemedi (%s): %s", repo, short_error(exc, 300))
                continue
            stop = threading.Event()
            watcher = threading.Thread(target=self._watch_progress, args=(repo, stop), name="yerel-indirme-izle",
                                       daemon=True)
            log.info("[yerel çeviri] indiriliyor: %s → %s", repo, cache)
            watcher.start()
            try:
                path = Path(snapshot_download(repo, cache_dir=cache, allow_patterns=PATTERNS, **extra))
                if model_complete(path):
                    self.progress = 1.0
                    return path
                last = LocalError(f"{repo}: indirilen dosyalar eksik")
            except Exception as exc:  # bağlantı koptu, disk doldu…
                last = exc
                log.warning("Çevrim dışı çeviri modeli indirilemedi (%s): %s", repo, short_error(exc, 300))
            finally:
                stop.set()
        raise LocalError(f"model indirilemedi ({short_error(last)})")

    # --- yükleme ----------------------------------------------------------------------------------
    def _devices(self, ct2) -> list[tuple[str, str]]:
        """Modelin deneneceği yerler. Varsayılan (auto) işlemcidir: oyun ekran kartını zaten sonuna kadar kullanır.
        Ölçüm: Remnant 2 açıkken ekran kartında bir çeviri ortalama 2,7 saniye sürdü (oyun yokken 0,4 sn),
        ekran kartı belleği de %97 doluydu; işlemcinin ise %80'i boştaydı. Ekran kartı yalnızca istenirse (cuda)."""
        want = str(self.cfg.get("translator.local_device") or "auto").lower()
        tries: list[tuple[str, str]] = []
        if want == "cuda":
            try:
                add_nvidia_dll_dirs()
                if ct2.get_cuda_device_count() > 0:
                    # Model dosyası 8 bitlik: int8_float16 yarı bellekle (~0,7 GB) aynı çeviriyi verir, oyuna yer kalır
                    pref = str(self.cfg.get("translator.local_compute_type") or "auto").strip().lower()
                    order = ("float16", "int8_float16") if pref == "float16" else ("int8_float16", "float16")
                    tries += [("cuda", c) for c in order]
            except Exception as exc:
                log.info("Ekran kartı çeviri için kullanılamıyor: %s", exc)
        tries.append(("cpu", "int8"))
        return tries

    def _threads(self) -> int:
        try:
            want = int(self.cfg.get("translator.local_threads", 0) or 0)
        except (TypeError, ValueError):
            want = 0
        return want if want > 0 else auto_threads()

    def _recently_failed(self) -> bool:
        return self._failed_at is not None and time.monotonic() - self._failed_at < RETRY_S

    def load(self, force: bool = False) -> bool:
        """Modeli belleğe yükler (yüklüyse dokunmaz). İndirilmemişse ya da açılamazsa False. Açılamadıysa bir süre
        yeniden denenmez (force: kullanıcı istedi, hemen dene): her çeviri isteğinde saniyelerce beklenmesin."""
        with self._lock:
            if self._translator is not None:
                return True
            if not force and self._recently_failed():
                return False
            path = self.model_dir()
            if path is None:
                if self.state != STATE_ERROR:
                    self.state = STATE_NONE
                return False
            self._set_state(STATE_LOADING, "Çevrim dışı çeviri modeli yükleniyor…")
            try:
                import ctranslate2
                from tokenizers import Tokenizer
                tokenizer = Tokenizer.from_file(str(path / "tokenizer.json"))
            except Exception as exc:
                self.error = short_error(exc)
                self._set_state(STATE_ERROR, f"Çevrim dışı çeviri açılamadı: {self.error}", "error")
                return False
            lang_tokens = {code for code in set(langs.NLLB_CODES.values()) if tokenizer.token_to_id(code) is not None}
            threads = self._threads()
            last: Exception | None = None
            for device, compute in self._devices(ctranslate2):
                try:
                    t0 = time.monotonic()
                    model = ctranslate2.Translator(str(path), device=device, compute_type=compute, inter_threads=1,
                                                   intra_threads=threads if device == "cpu" else 1)
                    self._translator, self._tokenizer, self._lang_tokens = model, tokenizer, lang_tokens
                    self.device, self.compute_type = device, compute
                    self.threads = threads if device == "cpu" else 1
                    self.model_name = self._repo_name(path)
                    took_load = (time.monotonic() - t0) * 1000
                    t1 = time.monotonic()
                    sample = self._translate(SELF_TEST[0], SELF_TEST[2], SELF_TEST[1], cache=False)   # ısınma
                    t2 = time.monotonic()
                    sample = self._translate(SELF_TEST[0], SELF_TEST[2], SELF_TEST[1], cache=False)   # deneme
                    if not sample.strip():        # model hiçbir şey üretmiyor: boş çeviri göstermektense kullanılmaz
                        raise LocalError("deneme çevirisi boş çıktı")
                    self.self_test = (sample, (time.monotonic() - t2) * 1000)
                    self.error = None
                    where = "ekran kartı" if device == "cuda" else f"işlemci, {threads} çekirdek"
                    log.info("Çevrim dışı çeviri: %s, %s (%s), yükleme %.0f ms, ilk çeviri %.0f ms; deneme: %r → %r "
                             "(%.0f ms)", self.model_name, where, compute, took_load, (t2 - t1) * 1000, SELF_TEST[0],
                             sample, self.self_test[1])
                    self._set_state(STATE_READY, f"Çevrim dışı çeviri hazır · {where} ({compute})", "ok")
                    return True
                except Exception as exc:
                    last = exc
                    self._translator = self._tokenizer = None
                    log.warning("Çevrim dışı çeviri modeli açılamadı (%s, %s): %s", device, compute, exc)
            self.error = short_error(last)
            self._set_state(STATE_ERROR, f"Çevrim dışı çeviri açılamadı: {self.error}", "error")
            return False

    @staticmethod
    def _repo_name(path: Path) -> str:
        for part in path.parts[::-1]:
            if part.startswith("models--"):
                return part.split("--")[-1]
        return path.name

    def unload(self) -> None:
        """Modeli bellekten çıkarır (ekran kartı belleği oyuna kalsın); dosyaları diskte durur."""
        with self._lock:
            if self._translator is None:
                return
            self._translator = None
            self._tokenizer = None
            self.state = STATE_NONE
            with self._sent_lock:
                self._sent.clear()               # (cümle belleği de: yeniden yüklenen model başka olabilir)
            log.info("[yerel çeviri] model bellekten çıkarıldı")

    def ensure_async(self, download: bool = True, load: bool = True, force: bool = False) -> None:
        """Arka planda: model yoksa indirir (download), sonra belleğe yükler (load). Az önce olmadıysa yeniden
        denenmez (force: kullanıcı kipi değiştirdi, hemen dene)."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            if self.ready or (not load and self.model_dir() is not None):
                return
            if not force and self._recently_failed():
                return
            self._failed_at = None

            def job() -> None:
                try:
                    if self.model_dir() is None:
                        if not download:
                            return
                        self.download()
                        if not load:
                            self._set_state(STATE_NONE, "Çevrim dışı çeviri modeli indirildi: internet kesilirse "
                                                        "kullanılacak", "ok")
                    if load:
                        self.load(force=True)
                except Exception as exc:  # indirme olmadı: program çevrim içi sürer
                    self.error = short_error(exc)
                    self._set_state(STATE_ERROR, f"Çevrim dışı çeviri modeli hazırlanamadı: {self.error}", "error")
            self._thread = threading.Thread(target=job, name="yerel-ceviri-hazirla", daemon=True)
            self._thread.start()

    # --- çeviri -----------------------------------------------------------------------------------
    def default_source(self) -> str:
        """Dil tahmin edilemezse varsayılan kaynak dil: ekran okuma dili."""
        return langs.base_code(self.cfg.get("ocr_language") or "en") or "en"

    def translate(self, text: str, target: str, source: str = "auto") -> tuple[str, str | None]:
        """(çeviri, kaynak dil). Model yüklü değilse ya da dil desteklenmiyorsa LocalError."""
        text = (text or "").strip()
        if not text:
            return "", None
        if self._translator is None:
            raise LocalError("çevrim dışı çeviri modeli hazır değil")
        src = source if source and source != "auto" else langs.guess_language(text, self.default_source())
        src_base, tgt_base = langs.base_code(src), langs.base_code(target)
        if src_base == tgt_base:
            return text, src_base                  # zaten hedef dilde (Türkçe yazı): çevrilmez
        return self._translate(text, target, src), src_base

    def _translate(self, text: str, target: str, source: str, cache: bool = True) -> str:
        model, tokenizer = self._translator, self._tokenizer
        if model is None or tokenizer is None:
            raise LocalError("çevrim dışı çeviri modeli hazır değil")
        src_code, tgt_code = langs.to_nllb(source), langs.to_nllb(target)
        if not src_code or not tgt_code or src_code not in self._lang_tokens or tgt_code not in self._lang_tokens:
            raise LocalError(f"çevrim dışı çeviri bu dili bilmiyor: {source} → {target}")
        soft, whole_caps = soften_caps(text, langs.base_code(source))
        sentences = split_sentences(soft)
        if not sentences:
            return ""
        # Cümle cümle önbellek: oyun yazıları kalıp cümlelerle doludur ("Lasts 60m and will stay in effect after
        # death.", "Only one Concoction may be active at a time." her eşyada aynı). Ölçüm: iki cümlelik
        # açıklama 0,55-0,6 sn sürüyordu; ikinci cümle bellekten gelince yalnızca yeni olan (kısa) cümle çevrilir.
        done: dict[int, str] = {}
        with self._sent_lock:
            for i, s in enumerate(sentences if cache else ()):
                hit = self._sent.get((src_code, tgt_code, s))
                if hit is not None:
                    self._sent.move_to_end((src_code, tgt_code, s))
                    done[i] = hit
            self.sent_hits += len(done)
        todo = [i for i in range(len(sentences)) if i not in done]
        if todo:
            fresh = [sentences[i] for i in todo]
            with self._tok_lock:
                batch = [[src_code] + tokenizer.encode(s, add_special_tokens=False).tokens[:MAX_PIECES] + ["</s>"]
                         for s in fresh]

            def pick(sentence: str, options: list[str]) -> str:
                """Seçeneklerden sayıları en iyi koruyan (eşitlikte modelin daha çok beğendiği, yani öndeki)."""
                return max(options, key=lambda o: numbers_kept(sentence, o)) if options else ""

            outputs = [pick(s, o) for s, o in zip(fresh, self._grouped(model, batch, tgt_code, self._beam()))]
            if any(numbers_kept(s, o) < 1.0 for s, o in zip(fresh, outputs)):
                # sayı düştü ("15%" yok): daha geniş aramayla bir daha; sayıları daha iyi koruyan alınır
                again = [pick(s, o) for s, o in zip(fresh, self._grouped(model, batch, tgt_code, 4, penalty=1.0))]
                outputs = [b if numbers_kept(s, b) > numbers_kept(s, a) else a
                           for s, a, b in zip(fresh, outputs, again)]
            with self._sent_lock:
                self.sent_new += len(todo)
                for i, s, o in zip(todo, fresh, outputs):
                    done[i] = o
                    if o and cache and self._translator is model:   # (model o arada değiştiyse saklanmaz)
                        self._sent[(src_code, tgt_code, s)] = o
                        self._sent.move_to_end((src_code, tgt_code, s))
                while len(self._sent) > SENTENCE_CACHE:
                    self._sent.popitem(last=False)
        out = " ".join(done[i] for i in range(len(sentences)) if done.get(i)).strip()
        if whole_caps and out:
            out = tr_upper(out) if langs.base_code(target) == "tr" else out.upper()
        return out

    def _beam(self) -> int:
        """Arama genişliği. Ayar 0 ise 2: bu model işlemcide belleği okuma hızıyla sınırlıdır (her parça için
        ağırlıkların tamamı bir kez okunur), 2 genişlik 1'e göre yalnızca ~%15 yavaştır (ölçüldü) ama çevirisi daha
        düzgündür; üstelik ikinci seçenek, sayısı düşen çevirinin yerine bedavaya kullanılabilir."""
        try:
            want = int(self.cfg.get("translator.local_beam", 0) or 0)
        except (TypeError, ValueError):
            want = 0
        return min(8, want) if want > 0 else 2

    def _pick(self) -> _Job | None:
        """Sıradaki isteklerden hangisinin partisi çalışsın (_q_lock tutulurken çağrılır): en önce gelen; o uzun bir
        cümleyse ve daha LONG_WAIT_S beklemediyse sıradaki ilk kısa yazı."""
        if not self._q:
            return None
        head = self._q[0]
        if head.key[3] and time.monotonic() - head.t < LONG_WAIT_S:
            return next((other for other in self._q if not other.key[3]), head)
        return head

    def _grouped(self, model, batch: list[list[str]], tgt_code: str, beam: int,
                 penalty: float = 1.1) -> list[list[str]]:
        """_run gibi, ama aynı anda gelen istekler (bir eşya kutusunun başlığı, türü, açıklaması, düğmeleri ayrı
        iş parçacıklarından gelir) modele tek partide verilir: model zaten aynı anda tek iş yapar; ayrı ayrı
        sıraya girince toplam süre cümlelerin toplamı kadar oluyordu, tek partide en uzun cümle kadar.

        Model boştayken gelen istek çok kısa bir süre (GATHER_S) aynı anda gelenleri bekler, sonra sırayı yürütür:
        partileri öncelik sırasıyla (bkz. _pick) kendi isteği çevrilene kadar çalıştırır, sonra sırayı bekleyenlerden
        birine devreder. Model doluyken gelenler birikir ve sıradaki partilerde birlikte gider.

        Kısa yazılar (başlık, etiket) uzun cümlelerle aynı partiye konmaz ve öne alınır: bir parti en uzun cümlesi
        bitince döner, kısa etiketin çevirisi uzun açıklamayı beklemesin; partinin üst sınırı (en uzun cümleye göre)
        kısa bir yazının saçmalayıp uzamasına da yer açmasın."""
        long = max(len(tokens) for tokens in batch) > SHORT_PIECES + 2      # (+2: dil belirteci ve cümle sonu)
        job = _Job(batch, (tgt_code, max(1, beam), penalty, long))
        with self._q_lock:
            self._q.append(job)
            lead = not self._q_busy
            if lead:
                self._q_busy = True
        if lead and GATHER_S > 0:
            time.sleep(GATHER_S)                  # aynı kutunun öteki yazıları da gelsin (kısalar öne alınır)
        while not job.finished:
            if not lead:
                job.event.wait()
                if job.finished:
                    break
                job.event.clear()                 # sıra bana devredildi
                lead = True
            group = [job]
            try:
                with self._q_lock:
                    first = self._pick() or job
                    found, count = [], 0
                    for other in self._q:
                        if other.key == first.key and (other is first or count + len(other.batch) <= MAX_GROUP):
                            found.append(other)
                            count += len(other.batch)
                    if found:
                        group = found
                    self._q[:] = [other for other in self._q if other not in group]
                outs = self._run(model, [tokens for other in group for tokens in other.batch], *group[0].key[:3])
                at = 0
                for other in group:
                    other.out = outs[at:at + len(other.batch)]
                    at += len(other.batch)
                self.groups += 1
                self.grouped += len(group)
            except BaseException as exc:          # hata partideki herkese bildirilir
                for other in group:
                    other.err = exc
            finally:
                nxt = None
                with self._q_lock:
                    self._q[:] = [other for other in self._q if other not in group]   # (hata olduysa da)
                    if job in group:              # kendi isteğim çevrildi: sırayı bekleyenlerden birine devret
                        nxt = self._pick()
                        if nxt is None:
                            self._q_busy = False
                for other in group:
                    other.finished = True
                    if other is not job:
                        other.event.set()
                if nxt is not None:
                    nxt.event.set()
        if job.err is not None:
            raise job.err
        return job.out or []

    @staticmethod
    def _run(model, batch: list[list[str]], tgt_code: str, beam: int, penalty: float = 1.1) -> list[list[str]]:
        """Her cümle için modelin seçenekleri (en beğendiği önde; arama genişliği kadar, en çok 4).
        Çıktının üst sınırı partinin en uzun cümlesine göredir; her cümlenin çıktısı kendi uzunluğunun sınırında
        kesilir (tek başına çevrilseydi de orada kesilirdi: partide olmak sonucu değiştirmesin)."""
        def limit(n: int) -> int:
            return min(256, 16 + 2 * n)
        beam = max(1, beam)
        results = model.translate_batch(
            batch, target_prefix=[[tgt_code]] * len(batch), beam_size=beam, num_hypotheses=min(beam, 4),
            repetition_penalty=penalty, no_repeat_ngram_size=3,
            max_decoding_length=limit(max(len(tokens) for tokens in batch)),
            max_input_length=MAX_PIECES + 8, max_batch_size=16)
        return [[detokenize(list(h)[:limit(len(tokens))]) for h in r.hypotheses] for tokens, r in zip(batch, results)]
