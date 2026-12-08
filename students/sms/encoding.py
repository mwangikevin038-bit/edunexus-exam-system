"""
SMS cost calculator — GSM-7 vs Unicode (UCS-2) unit math.

The carrier bills per *segment*, not per character:

    GSM-7   <= 160 chars -> 1 unit;  multipart -> 153 chars/unit
    Unicode <=  70 chars -> 1 unit;  multipart ->  67 chars/unit

A single emoji (or any char outside GSM 03.38) forces the whole message
into Unicode — which is exactly why the compose studio shows a live
encoding badge: one 😀 turns a 150-char notice from 1 unit into 3.
"""
import math

# ── GSM 03.38 basic character set (each counts as 1) ──────────────────────
_GSM7_BASIC = set(
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ"
    " !\"#$%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§"
    "¿abcdefghijklmnopqrstuvwxyzäöñüà\f"
)

# ── GSM 03.38 extension table (each counts as 2 — ESC + char) ─────────────
_GSM7_EXT = set("^{}\\[~]|€")

GSM7_SINGLE_LIMIT = 160   # chars in a single-segment GSM-7 message
GSM7_MULTI_UNIT = 153     # chars per segment once multipart
UNICODE_SINGLE_LIMIT = 70   # chars in a single-segment Unicode message
UNICODE_MULTI_UNIT = 67     # chars per segment once multipart


def is_gsm7(text):
    """True when every character fits the GSM-7 alphabet."""
    return all(ch in _GSM7_BASIC or ch in _GSM7_EXT for ch in text)


def _gsm7_length(text):
    """GSM-7 length where extension-table characters cost 2 (ESC + char)."""
    return sum(2 if ch in _GSM7_EXT else 1 for ch in text)


def analyze(text):
    """Full cost breakdown for one rendered message.

    Returns a dict:
        encoding    'GSM-7' | 'Unicode'
        chars       character count (code points)
        units       SMS segments billed (0 for an empty message)
        limit       single-segment char limit for this encoding
        per_segment chars per segment when multipart
        multipart   bool — message spans more than one segment
    """
    text = text or ""
    chars = len(text)
    if chars == 0:
        return {
            "encoding": "GSM-7", "chars": 0, "units": 0,
            "limit": GSM7_SINGLE_LIMIT, "per_segment": GSM7_SINGLE_LIMIT,
            "multipart": False,
        }

    if is_gsm7(text):
        length = _gsm7_length(text)
        if length <= GSM7_SINGLE_LIMIT:
            units, limit, per = 1, GSM7_SINGLE_LIMIT, GSM7_SINGLE_LIMIT
        else:
            units = math.ceil(length / GSM7_MULTI_UNIT)
            limit, per = GSM7_SINGLE_LIMIT, GSM7_MULTI_UNIT
        return {
            "encoding": "GSM-7", "chars": chars, "units": units,
            "limit": limit, "per_segment": per, "multipart": units > 1,
        }

    if chars <= UNICODE_SINGLE_LIMIT:
        units, per = 1, UNICODE_SINGLE_LIMIT
    else:
        units = math.ceil(chars / UNICODE_MULTI_UNIT)
        per = UNICODE_MULTI_UNIT
    return {
        "encoding": "Unicode", "chars": chars, "units": units,
        "limit": UNICODE_SINGLE_LIMIT, "per_segment": per,
        "multipart": units > 1,
    }


def sms_units(text):
    """Just the billed units for one message."""
    return analyze(text)["units"]


def analyze_many(messages):
    """Aggregate cost across many rendered messages (units vary per
    recipient when the body is personalized, so billing sums each one)."""
    total = 0
    max_units = 1
    encoding = "GSM-7"
    for msg in messages:
        info = analyze(msg)
        total += info["units"]
        max_units = max(max_units, info["units"])
        if info["encoding"] == "Unicode":
            encoding = "Unicode"
    return {"units": total, "max_units": max_units, "encoding": encoding}
