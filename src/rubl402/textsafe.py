"""Текст модели, который разрешено показать покупателю или владельцу."""

import re
import unicodedata

_LINK = re.compile(
    r"(?:[a-z][a-z0-9+.-]*://|www\.)[^\s]+"
    r"|(?:[\w-]+\s*\.\s*)+(?:[^\W\d_]{2,}|[0-9]{1,3})(?:[/:?#][^\s]*)?",
    re.IGNORECASE,
)
_HIDDEN = {"Cc", "Cf", "Cs", "Co", "Cn", "Mn", "Me"}


def strip_links(text: str) -> str:
    text = re.sub(r"\[\s*\.\s*\]|[。｡]", ".", text)
    return _LINK.sub("[ссылка удалена]", text)


def clean_model_text(text: str, limit: int) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = "".join(
        " " if c.isspace() else c
        for c in text
        if c.isspace() or unicodedata.category(c) not in _HIDDEN
    )
    return strip_links(strip_links(" ".join(text.split()))[:limit])[:limit]
