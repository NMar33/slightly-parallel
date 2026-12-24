"""A name as a short code: one rule, with the letters each place allows."""
import re

ASCII = re.compile(r"[^a-z0-9_-]+")
ANY_LANGUAGE = re.compile(r"[^\w-]+")
LIMIT = 40


def slugify(name: str, other: re.Pattern[str] = ASCII) -> str:
    return other.sub("-", name.strip().lower()).strip("-")[:LIMIT]
