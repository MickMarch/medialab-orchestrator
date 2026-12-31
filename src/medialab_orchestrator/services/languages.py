"""Languages as TMDB names them (ISO 639-1) and as media files are tagged (either
code of ISO 639-2, or a tag like ``pt-BR``)."""

from __future__ import annotations

ENGLISH = "en"

_LANGUAGES: dict[str, tuple[str, tuple[str, ...]]] = {
    "af": ("Afrikaans", ("afr",)),
    "ar": ("Arabic", ("ara",)),
    "bg": ("Bulgarian", ("bul",)),
    "bn": ("Bengali", ("ben",)),
    "bs": ("Bosnian", ("bos",)),
    "ca": ("Catalan", ("cat",)),
    "cs": ("Czech", ("ces", "cze")),
    "cy": ("Welsh", ("cym", "wel")),
    "da": ("Danish", ("dan",)),
    "de": ("German", ("deu", "ger")),
    "el": ("Greek", ("ell", "gre")),
    "en": ("English", ("eng",)),
    "es": ("Spanish", ("spa",)),
    "et": ("Estonian", ("est",)),
    "eu": ("Basque", ("eus", "baq")),
    "fa": ("Persian", ("fas", "per")),
    "fi": ("Finnish", ("fin",)),
    "fr": ("French", ("fra", "fre")),
    "ga": ("Irish", ("gle",)),
    "gl": ("Galician", ("glg",)),
    "he": ("Hebrew", ("heb",)),
    "hi": ("Hindi", ("hin",)),
    "hr": ("Croatian", ("hrv", "scr")),
    "hu": ("Hungarian", ("hun",)),
    "id": ("Indonesian", ("ind",)),
    "is": ("Icelandic", ("isl", "ice")),
    "it": ("Italian", ("ita",)),
    "ja": ("Japanese", ("jpn",)),
    "ka": ("Georgian", ("kat", "geo")),
    "kk": ("Kazakh", ("kaz",)),
    "kn": ("Kannada", ("kan",)),
    "ko": ("Korean", ("kor",)),
    "lt": ("Lithuanian", ("lit",)),
    "lv": ("Latvian", ("lav",)),
    "mk": ("Macedonian", ("mkd", "mac")),
    "ml": ("Malayalam", ("mal",)),
    "mn": ("Mongolian", ("mon",)),
    "mr": ("Marathi", ("mar",)),
    "ms": ("Malay", ("msa", "may")),
    "nl": ("Dutch", ("nld", "dut")),
    "no": ("Norwegian", ("nor", "nob", "nno", "nb", "nn")),
    "pa": ("Punjabi", ("pan",)),
    "pl": ("Polish", ("pol",)),
    "pt": ("Portuguese", ("por",)),
    "ro": ("Romanian", ("ron", "rum")),
    "ru": ("Russian", ("rus",)),
    "sk": ("Slovak", ("slk", "slo")),
    "sl": ("Slovenian", ("slv",)),
    "sq": ("Albanian", ("sqi", "alb")),
    "sr": ("Serbian", ("srp", "scc")),
    "sv": ("Swedish", ("swe",)),
    "ta": ("Tamil", ("tam",)),
    "te": ("Telugu", ("tel",)),
    "th": ("Thai", ("tha",)),
    "tl": ("Filipino", ("tgl", "fil")),
    "tr": ("Turkish", ("tur",)),
    "uk": ("Ukrainian", ("ukr",)),
    "ur": ("Urdu", ("urd",)),
    "vi": ("Vietnamese", ("vie",)),
    "zh": ("Chinese", ("zho", "chi", "cmn", "yue", "cn")),
}
_CODES = {
    code: language for language, (_, codes) in _LANGUAGES.items() for code in (language, *codes)
}


def language_of(tag: str | None) -> str | None:
    """The ISO 639-1 code; ``None`` for no tag, ``und`` and what is not known here."""
    return _CODES.get((tag or "").strip().casefold().replace("_", "-").split("-")[0])


def language_name(language: str) -> str:
    return _LANGUAGES[language][0]
