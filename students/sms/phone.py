"""
Phone normalizer — Kenyan local formats to E.164.

Accepts the shapes that actually appear in school spreadsheets::

    0712345678    0112345678     (local, 10 digits, leading 0)
    712345678     112345678      (local without leading 0, 9 digits)
    254712345678  +254712345678  (international)
    0712 345 678  0712-345-678   (spaces / dashes / dots / parens)

Returns ``'+254XXXXXXXXX'`` (E.164, Kenya) or ``None`` when the number
cannot be a Kenyan mobile — malformed numbers are flagged *before* billing
so the school is never charged for undeliverable traffic.
"""
import re

# Anything that is not part of a phone number (spaces, dashes, dots,
# parens, brackets …) is stripped before parsing.
_NON_DIGIT_RE = re.compile(r"[^\d+]")

# Kenyan mobile subscribers dial 07XXXXXXXX / 01XXXXXXXX (10 digits) or the
# network prefix 7XXXXXXXX / 1XXXXXXXX (9 digits). Anything else (e.g. fixed
# lines 020…, short codes, 08xx) is not an SMS-capable mobile number here.
_MOBILE_TAIL_RE = re.compile(r"^[71]\d{8}$")


def normalize_phone(raw):
    """Normalize ``raw`` to E.164 ``+254…`` or ``None`` if malformed.

    Never raises — callers treat ``None`` as "invalid number" and skip
    billing for it.
    """
    if raw is None:
        return None
    cleaned = _NON_DIGIT_RE.sub("", str(raw)).strip()
    if not cleaned:
        return None

    # Drop a single leading '+' (kept only as a marker, digits carry the rest).
    had_plus = cleaned.startswith("+")
    digits = cleaned[1:] if had_plus else cleaned

    # 0XXXXXXXXX -> 254XXXXXXXXX
    if len(digits) == 10 and digits.startswith("0"):
        digits = "254" + digits[1:]
    # 7XXXXXXXX / 1XXXXXXXX -> 254XXXXXXXXX
    elif len(digits) == 9:
        digits = "254" + digits
    # 254XXXXXXXXX stays as-is
    elif len(digits) != 12:
        return None

    if not digits.startswith("254"):
        return None
    if not _MOBILE_TAIL_RE.match(digits[3:]):
        return None
    return "+" + digits


def is_valid_phone(raw):
    """Convenience predicate — ``True`` only for normalize-able numbers."""
    return normalize_phone(raw) is not None


def mask_phone(e164):
    """``+254712345678`` -> ``+2547***5678`` for logs/previews."""
    if not e164 or len(e164) < 9:
        return e164 or ""
    return e164[:6] + "***" + e164[-4:]


def display_phone(e164):
    """``+254712345678`` -> ``0712 345 678`` (local display format)."""
    if not e164 or not e164.startswith("+254") or len(e164) != 13:
        return e164 or ""
    return "0" + e164[4:7] + " " + e164[7:10] + " " + e164[10:]
