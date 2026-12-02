import re
import unicodedata


def plain(text: str) -> str:
    bare = "".join(ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.combining(ch))
    return "".join(ch for ch in unicodedata.normalize("NFC", bare).casefold() if ch.isalnum())


def slug(text: str, length: int) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:length]


def preview_name(key: str, target: str, title: str) -> str:
    name = slug(title, 60).strip("-")
    return f"{key}-{target}-{name}.jpg" if name else f"{key}-{target}.jpg"
