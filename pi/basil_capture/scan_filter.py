"""Which scans are rejected before they reach the server.

Kept apart from the two readers (barcode_reader.py needs evdev, ssi_scanner.py
pyserial) so both share one rule and it can be tested on any machine.
"""
import re
from urllib.parse import urlsplit

# Scans matching any of these are rejected rather than sent to Grocy. The
# default catches URL QR codes, e.g. the "SmartLabel" codes next to UPCs.
DEFAULT_REJECT_PATTERNS = [r"^[a-z][a-z0-9+.-]*://", r"^www\."]


def compile_patterns(patterns):
    """Config patterns (None for the default) -> compiled, case-insensitive."""
    if patterns is None:
        patterns = DEFAULT_REJECT_PATTERNS
    return [re.compile(p, re.IGNORECASE) for p in patterns]


def is_gs1_digital_link(code):
    """True if `code` is a GS1 Digital Link URL carrying a valid GTIN.

    That is an http(s) URL, on any domain, whose path has a segment "01"
    followed by a 14-digit GTIN with a correct check digit. basil-server
    reduces such a URL to its GTIN and finds the product, so it is a product
    code even though it looks like a web address.
    """
    try:
        parts = urlsplit(code.strip())
    except ValueError:
        return False
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return False
    segments = parts.path.split("/")
    for i, segment in enumerate(segments[:-1]):
        if segment == "01" and _valid_gtin14(segments[i + 1]):
            return True
    return False


def _valid_gtin14(digits):
    if len(digits) != 14 or not digits.isascii() or not digits.isdigit():
        return False
    # Weights 3,1,3,... from the right over the first 13 digits.
    total = sum(int(d) * (3 if i % 2 == 0 else 1)
                for i, d in enumerate(reversed(digits[:13])))
    return (10 - total % 10) % 10 == int(digits[13])


def is_rejected(code, compiled_patterns):
    """True if a scan matches a reject pattern and is not a GS1 Digital Link.

    A Digital Link is exempt from every pattern, the user's own included.
    """
    if not any(p.search(code) for p in compiled_patterns):
        return False
    return not is_gs1_digital_link(code)
