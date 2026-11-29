"""Preset tasks the public demo can run with one click.

Visitors can also post their own function-to-spec task (POST /v1/demo/custom in
server.py), validated and capped the same way as these presets.
"""

PRESETS = {
    "phone": {
        "label": "US phone number normalizer",
        "blurb": "Turn any common US phone format into +1XXXXXXXXXX and reject everything else.",
        "routing": "best_value",
        "function": "normalize_phone",
        "description": "Take a US phone number in any common format and return it in E.164 form "
                       "(+1XXXXXXXXXX). Raise ValueError for anything that is not a valid US number.",
        "examples": [["(425) 555-0143", "+14255550143"], ["1-425-555-0143", "+14255550143"]],
        "hidden_tests": [["(425) 555-0143", "+14255550143"], ["425.555.0143", "+14255550143"],
                         ["+1 425 555 0143", "+14255550143"], ["12345", "raises ValueError"],
                         ["+44 20 7946 0958", "raises ValueError"], ["055-555-0143", "raises ValueError"]],
    },
    "duration": {
        "label": "Duration parser",
        "blurb": "Read strings like '1h 5m 10s' as seconds, with strict rules on order and units.",
        "routing": "best_value",
        "function": "parse_duration",
        "description": "Convert a duration string such as '1h30m', '45s', '2h' or '1h 5m 10s' into a whole "
                       "number of seconds (int). Units are h, m and s; each may appear at most once and only "
                       "in the order h, m, s; spaces between parts are allowed. Raise ValueError for an empty "
                       "string, an unknown unit, a repeated or out-of-order unit, or a unit with no number.",
        "examples": [["1h30m", 5400], ["45s", 45], ["5x", "raises ValueError"]],
        "hidden_tests": [["2h", 7200], ["1h 5m 10s", 3910], ["90m", 5400], ["0s", 0],
                         ["", "raises ValueError"], ["m30", "raises ValueError"],
                         ["30s1m", "raises ValueError"], ["1h1h", "raises ValueError"], ["h", "raises ValueError"]],
    },
    "iban": {
        "label": "IBAN validator",
        "blurb": "Check bank account numbers with the ISO 13616 mod-97 rule. Routed for quality.",
        "routing": "quality",
        "function": "is_valid_iban",
        "description": "Return True if the string is a valid IBAN and False otherwise. Ignore spaces and "
                       "letter case. After removing spaces it must be 15 to 34 characters, letters and digits "
                       "only, start with a two-letter country code followed by two check digits, and pass the "
                       "ISO 13616 mod-97 check (move the first four characters to the end, replace letters "
                       "with numbers A=10 ... Z=35, and the result mod 97 must equal 1). Never raise.",
        "examples": [["GB82 WEST 1234 5698 7654 32", True], ["GB82 WEST 1234 5698 7654 33", False]],
        "hidden_tests": [["DE89370400440532013000", True], ["gb82west12345698765432", True],
                         ["FR1420041010050500013M02606", True], ["NL91ABNA0417164300", True],
                         ["GB82WEST1234569876543", False], ["12GBWEST12345698765432", False],
                         ["", False], ["GB82-WEST-1234-5698-7654-32", False]],
    },
}


def public_presets() -> list[dict]:
    """What the page may show: never the hidden tests."""
    return [{"id": k, "label": p["label"], "blurb": p["blurb"], "routing": p["routing"],
             "function": p["function"], "examples": p["examples"], "hidden_test_count": len(p["hidden_tests"])}
            for k, p in PRESETS.items()]
