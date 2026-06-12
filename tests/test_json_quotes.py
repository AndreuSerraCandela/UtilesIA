"""Prueba rapida: comillas en description y JSON parcial."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import app

BROKEN = r"""[
    {"description":"REDUCTORA PRESION DOSFS 1' HONEYWELL","quantity":2.0,"vendorItemNo":"132556"},
    {"description":"MANOMETRO GLICERINA 63 1/4 6 BAR","quantity":5.0,"vendorItemNo":"76982"},
    {"description":"MANOMETRO GLICERINA 63 1/410 BAR","quantity":5.0,"vendorItemNo":"76983"},
    {"description":"MACHON REDUCIDO LATON 1/2" x 3/4","quantity":5.0,"vendorItemNo":"34860"},
    {"description":"MACHON REDUCIDO LATON 3/4" x 1","quantity":5.0,"vendorItemNo":"34862"}
]"""


def test_quote_repair_full_parse():
    text, ok, _rep, partial = app.normalize_assistant_json_text(BROKEN)
    data = json.loads(text)
    assert ok is True
    assert partial is False
    assert len(data) == 5
    assert '1/2' in data[3]["description"]


def test_partial_marks_not_ok_when_repair_disabled():
    os.environ["UTILESIA_REPAIR_JSON_INNER_QUOTES"] = "0"
    try:
        text, ok, _rep, partial = app.normalize_assistant_json_text(BROKEN)
        data = json.loads(text)
        assert len(data) == 3
        assert ok is False
        assert partial is True
    finally:
        os.environ.pop("UTILESIA_REPAIR_JSON_INNER_QUOTES", None)


if __name__ == "__main__":
    test_quote_repair_full_parse()
    test_partial_marks_not_ok_when_repair_disabled()
    print("OK")
