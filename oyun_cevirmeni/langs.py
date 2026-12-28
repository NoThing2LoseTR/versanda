"""Dil adları ve servisler arası dil kodu dönüşümleri."""
from __future__ import annotations

import re

TR_NAMES = {
    "tr": "Türkçe", "en": "İngilizce", "ru": "Rusça", "de": "Almanca", "fr": "Fransızca",
    "es": "İspanyolca", "pt": "Portekizce", "it": "İtalyanca", "pl": "Lehçe", "uk": "Ukraynaca",
    "ar": "Arapça", "nl": "Felemenkçe", "sv": "İsveççe", "cs": "Çekçe", "ro": "Rumence",
    "hu": "Macarca", "el": "Yunanca", "zh": "Çince", "zh-cn": "Çince", "ja": "Japonca",
    "ko": "Korece", "fi": "Fince", "da": "Danca", "no": "Norveççe", "nb": "Norveççe",
    "bg": "Bulgarca", "sr": "Sırpça", "hr": "Hırvatça", "sk": "Slovakça", "sl": "Slovence",
    "az": "Azerice", "fa": "Farsça", "he": "İbranice", "hi": "Hintçe", "id": "Endonezce",
    "vi": "Vietnamca", "th": "Tayca", "kk": "Kazakça", "be": "Belarusça", "lt": "Litvanca",
    "lv": "Letonca", "et": "Estonca", "ka": "Gürcüce", "hy": "Ermenice", "ms": "Malayca",
}

EN_NAMES = {
    "tr": "Turkish", "en": "English", "ru": "Russian", "de": "German", "fr": "French",
    "es": "Spanish", "pt": "Portuguese", "it": "Italian", "pl": "Polish", "uk": "Ukrainian",
    "ar": "Arabic", "nl": "Dutch", "sv": "Swedish", "cs": "Czech", "ro": "Romanian",
    "hu": "Hungarian", "el": "Greek", "zh": "Simplified Chinese", "ja": "Japanese",
    "ko": "Korean", "fi": "Finnish", "da": "Danish", "no": "Norwegian", "bg": "Bulgarian",
    "sr": "Serbian", "hr": "Croatian", "sk": "Slovak", "az": "Azerbaijani", "fa": "Persian",
}

NLLB_CODES = {
    "tr": "tur_Latn", "en": "eng_Latn", "ru": "rus_Cyrl", "de": "deu_Latn", "fr": "fra_Latn", "es": "spa_Latn",
    "pt": "por_Latn", "it": "ita_Latn", "pl": "pol_Latn", "uk": "ukr_Cyrl", "ar": "arb_Arab", "nl": "nld_Latn",
    "sv": "swe_Latn", "cs": "ces_Latn", "ro": "ron_Latn", "hu": "hun_Latn", "el": "ell_Grek", "zh": "zho_Hans",
    "zh-cn": "zho_Hans", "zh-tw": "zho_Hant", "ja": "jpn_Jpan", "ko": "kor_Hang", "fi": "fin_Latn",
    "da": "dan_Latn", "no": "nob_Latn", "nb": "nob_Latn", "bg": "bul_Cyrl", "sr": "srp_Cyrl", "hr": "hrv_Latn",
    "sk": "slk_Latn", "sl": "slv_Latn", "az": "azj_Latn", "fa": "pes_Arab", "he": "heb_Hebr", "iw": "heb_Hebr",
    "hi": "hin_Deva", "id": "ind_Latn", "vi": "vie_Latn", "th": "tha_Thai", "kk": "kaz_Cyrl", "be": "bel_Cyrl",
    "lt": "lit_Latn", "lv": "lvs_Latn", "et": "est_Latn", "ka": "kat_Geor", "hy": "hye_Armn", "ms": "zsm_Latn",
}


def to_nllb(code: str | None) -> str | None:
    """Dil kodunun NLLB belirteci ("en" → "eng_Latn"); bilinmiyorsa None."""
    if not code:
        return None
    low = code.lower().replace("_", "-")
    return NLLB_CODES.get(low) or NLLB_CODES.get(base_code(low))


# Latin harfli dillerin en sık sözcükleri (kaynak dili internet olmadan kabaca tahmin etmek için)
_STOPWORDS = {
    "tr": "ve bir bu için ile değil var yok çok daha gibi kadar ama ne mi mı mu mü evet hayır ben sen biz siz "
          "şu nasıl neden tamam lütfen olarak olan sonra önce her en de da ki ya veya hasar saniye sürer artırır "
          "azaltır kullan satın geri",
    "en": "the and of to a in is you that it for on with as are this be at or by from your have not will can "
          "all an was but they we he she his her their what when which who how if no yes do does my me our "
          "damage increases reduces lasts seconds",
    "de": "der die das und ist nicht ein eine mit auf für von zu den dem ich du wir sie es im auch sich als "
          "bei nach wie oder aber wenn nur noch wird sind hat",
    "fr": "le la les des est et un une pour dans que qui pas vous nous avec sur au aux du ce cette ne se "
          "plus par mais ou où je tu il elle sont être avoir",
    "es": "el la los las es y un una para que de en no con por se del al lo como más pero sus le ya o "
          "este esta son fue ha muy sin sobre",
    "it": "il lo la gli le è e un una per che di in non con del della dei si da come più ma anche sono "
          "al alla nel nella questo questa",
    "pt": "o a os as é e um uma para que de em não com por do da dos das se na no mais como mas ao "
          "foi são ser tem você",
    "pl": "i w nie na się z do to że jest jak ale o po co tak za od przez czy już tylko był być ma",
    "nl": "de het een en van ik te dat die in is niet zijn op aan met als voor er maar om ook dan wat",
}
_STOPSETS = {lang: frozenset(words.split()) for lang, words in _STOPWORDS.items()}
_TR_ONLY = frozenset("ğĞıİşŞ")
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)


def guess_language(text: str, default: str = "en") -> str:
    """Yazının dilini internet olmadan kabaca tahmin eder: önce alfabe (Kiril, Arap, Çin, Japon, Kore, Yunan…),
    Latin harfliyse en sık sözcükler ve Türkçeye özgü harfler. Karar verilemezse default (ekran okuma dili).
    Yalnızca çevrim dışı çeviride kaynak dili seçmek ve Türkçe yazıyı çevirmemek için; Google kendi tanır."""
    counts: dict[str, int] = {}
    for ch in text or "":
        o = ord(ch)
        if 0x0400 <= o <= 0x04FF:
            key = "cyr"
        elif 0x0600 <= o <= 0x06FF or 0x0750 <= o <= 0x077F:
            key = "ar"
        elif 0x3040 <= o <= 0x30FF:
            key = "ja"
        elif 0xAC00 <= o <= 0xD7AF:
            key = "ko"
        elif 0x4E00 <= o <= 0x9FFF:
            key = "han"
        elif 0x0370 <= o <= 0x03FF:
            key = "el"
        elif 0x0590 <= o <= 0x05FF:
            key = "he"
        elif 0x0E00 <= o <= 0x0E7F:
            key = "th"
        elif 0x0900 <= o <= 0x097F:
            key = "hi"
        elif ch.isalpha():
            key = "lat"
        else:
            continue
        counts[key] = counts.get(key, 0) + 1
    if not counts:
        return base_code(default) or "en"
    top = max(counts, key=lambda k: counts[k])
    if top == "cyr":
        low = (text or "").lower()
        if any(ch in low for ch in "іїєґ"):
            return "uk"
        return "ru"
    if top == "han":
        return "ja" if counts.get("ja") else "zh"
    if top != "lat":
        return top
    words = [w.lower() for w in _WORD.findall(text or "")]
    scores = {lang: sum(1 for w in words if w in stop) for lang, stop in _STOPSETS.items()}
    if any(ch in _TR_ONLY for ch in text or ""):
        scores["tr"] = scores.get("tr", 0) + 2
    best = max(scores, key=lambda k: scores[k])
    fallback = base_code(default) or "en"
    # Tek bir ortak sözcük ("a", "de", "die", "in") dili değiştirmez; eşitlikte de ekran okuma dili geçerlidir
    if scores[best] < 2 or (fallback in scores and scores[fallback] >= scores[best]):
        return fallback
    return best


def base_code(code: str | None) -> str:
    return (code or "").split("-")[0].split("_")[0].lower()


def tr_name(code: str | None) -> str:
    if not code:
        return "?"
    low = code.lower()
    return TR_NAMES.get(low) or TR_NAMES.get(base_code(code)) or code.upper()


def en_name(code: str | None) -> str:
    return EN_NAMES.get(base_code(code)) or (code or "English")


def to_google(code: str | None) -> str:
    """Dil kodunu Google Translate koduna çevirir."""
    if not code or code == "auto":
        return "auto"
    special = {"zh": "zh-CN", "zh-cn": "zh-CN", "zh-tw": "zh-TW", "he": "iw", "jw": "jw", "nb": "no", "nn": "no"}
    return special.get(code.lower(), code)


def to_microsoft(code: str | None) -> str:
    """Dil kodunu Microsoft Translator koduna çevirir. "auto" ya da boş: "" (Microsoft dili kendisi algılar)."""
    if not code or code == "auto":
        return ""
    special = {"zh": "zh-Hans", "zh-cn": "zh-Hans", "zh-hans": "zh-Hans", "zh-tw": "zh-Hant", "zh-hant": "zh-Hant",
               "iw": "he", "no": "nb", "nn": "nb", "tl": "fil", "jw": "jv", "sr": "sr-Cyrl", "pt-pt": "pt-PT",
               "fr-ca": "fr-CA"}
    low = code.lower()
    return special.get(low) or special.get(base_code(low)) or base_code(low)


def to_deepl_target(code: str) -> str:
    special = {"en": "EN-US", "pt": "PT-BR", "zh": "ZH-HANS", "zh-cn": "ZH-HANS", "nb": "NB", "no": "NB"}
    return special.get(code.lower(), base_code(code).upper())


def to_deepl_source(code: str) -> str:
    return base_code(code).upper()


def ocr_display_name(tag: str) -> str:
    return f"{tr_name(base_code(tag))} ({tag})"
