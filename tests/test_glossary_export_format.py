"""The pivot and the three file forms, without a database."""
from __future__ import annotations

import csv
import datetime as dt
import io
import uuid
import zipfile
from dataclasses import dataclass, field

import pytest
from openpyxl import load_workbook

from translation_service.glossary.export import (
    CSV_MEDIA_TYPE,
    XLSX_MEDIA_TYPE,
    pivot_rows,
    protect_csv_cell,
    to_csv,
    to_json_payload,
    to_xlsx,
)
from translation_service.glossary.languages import ENTRY_LANGUAGES, TEMPLATE_HEADERS

FARMING = "ವ್ಯವಸಾಯ"
START = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
_counter = iter(range(1, 10_000))


@dataclass
class Row:
    english_term: str
    language: str
    native_term: str
    created_at: dt.datetime = field(default_factory=lambda: START + dt.timedelta(minutes=next(_counter)))
    id: uuid.UUID = field(default_factory=uuid.uuid4)


def column(code: str) -> int:
    return 1 + ENTRY_LANGUAGES.index(code)


def test_a_single_entry_is_one_row_with_the_term_in_its_language_column():
    rows = pivot_rows([Row("farming", "kn", FARMING)])
    assert len(rows) == 1
    assert len(rows[0]) == 23
    assert rows[0][0] == "farming"
    assert rows[0][column("kn")] == FARMING
    assert [cell for i, cell in enumerate(rows[0]) if i not in (0, column("kn"))] == [""] * 21


def test_entries_of_one_english_term_share_a_row():
    rows = pivot_rows([Row("farming", "kn", FARMING), Row("farming", "hi", "खेती"), Row("farming", "ta", "விவசாயம்")])
    assert len(rows) == 1
    assert (rows[0][column("kn")], rows[0][column("hi")], rows[0][column("ta")]) == (FARMING, "खेती", "விவசாயம்")


def test_grouping_ignores_case_and_the_first_spelling_created_wins():
    first = Row("Farming", "kn", FARMING)
    second = Row("farming", "hi", "खेती")
    rows = pivot_rows([second, first])
    assert len(rows) == 1
    assert rows[0][0] == "Farming"
    assert (rows[0][column("kn")], rows[0][column("hi")]) == (FARMING, "खेती")


def test_rows_are_ordered_by_english_term_ignoring_case():
    rows = pivot_rows([Row("water", "kn", "ನೀರು"), Row("Apple", "kn", "ಸೇಬು"), Row("farming", "kn", FARMING)])
    assert [r[0] for r in rows] == ["Apple", "farming", "water"]


def test_several_native_terms_in_one_language_give_extra_rows_repeating_the_english_term():
    rows = pivot_rows([Row("farming", "kn", FARMING), Row("farming", "kn", "ಕೃಷಿ"), Row("farming", "hi", "खेती")])
    assert len(rows) == 2
    assert [r[0] for r in rows] == ["farming", "farming"]
    assert [r[column("kn")] for r in rows] == [FARMING, "ಕೃಷಿ"]
    assert [r[column("hi")] for r in rows] == ["खेती", ""]


def test_extra_rows_follow_creation_order():
    later = Row("farming", "kn", "ಕೃಷಿ")
    earlier = Row("farming", "kn", FARMING, created_at=later.created_at - dt.timedelta(days=1))
    assert [r[column("kn")] for r in pivot_rows([later, earlier])] == [FARMING, "ಕೃಷಿ"]


def test_no_entries_means_no_rows():
    assert pivot_rows([]) == []


def test_a_csv_cell_that_looks_like_a_formula_gets_a_leading_quote():
    for value in ("=1+1", "+1", "-1", "@SUM(A1)", "\t=1", "\r=1"):
        assert protect_csv_cell(value) == "'" + value
    for value in ("farming", "a=b", "", FARMING, "'=x"):
        assert protect_csv_cell(value) == value


def test_csv_starts_with_a_bom_and_the_template_headers():
    data = to_csv([])
    assert data.startswith("﻿".encode())
    text = data.decode("utf-8-sig")
    assert next(csv.reader(io.StringIO(text))) == list(TEMPLATE_HEADERS)


def test_csv_round_trips_indic_text_and_commas_and_quotes():
    rows = [["farming, of \"land\"", *[FARMING if code == "kn" else "" for code in ENTRY_LANGUAGES]]]
    parsed = list(csv.reader(io.StringIO(to_csv(rows).decode("utf-8-sig"))))
    assert parsed[1] == rows[0]


def test_csv_protects_formula_looking_cells_and_only_those():
    rows = [["=cmd|' /C calc'!A0", *[""] * 22], ["safe", *["@x" if code == "kn" else "" for code in ENTRY_LANGUAGES]]]
    parsed = list(csv.reader(io.StringIO(to_csv(rows).decode("utf-8-sig"))))
    assert parsed[1][0] == "'=cmd|' /C calc'!A0"
    assert parsed[2][0] == "safe"
    assert parsed[2][column("kn")] == "'@x"


def test_xlsx_has_one_sheet_named_sheet1_with_the_template_headers():
    workbook = load_workbook(io.BytesIO(to_xlsx([])))
    assert workbook.sheetnames == ["Sheet1"]
    assert [cell.value for cell in workbook["Sheet1"][1]] == list(TEMPLATE_HEADERS)
    assert workbook["Sheet1"].max_row == 1


def test_xlsx_rows_hold_the_pivoted_terms_as_strings():
    rows = pivot_rows([Row("farming", "kn", FARMING), Row("farming", "kn", "ಕೃಷಿ"), Row("water", "hi", "पानी")])
    sheet = load_workbook(io.BytesIO(to_xlsx(rows)))["Sheet1"]
    values = [[cell.value for cell in row] for row in sheet.iter_rows(min_row=2)]
    assert len(values) == 3
    assert values[0][0] == "farming" and values[0][column("kn")] == FARMING
    assert values[1][0] == "farming" and values[1][column("kn")] == "ಕೃಷಿ"
    assert values[2][0] == "water" and values[2][column("hi")] == "पानी"
    assert all(cell.data_type == "s" for row in sheet.iter_rows(min_row=1) for cell in row if cell.value is not None)


@pytest.mark.parametrize("value", ["=1+1", "+1+1", "-1+1", "@SUM(1)", "=HYPERLINK(\"http://x\")"])
def test_xlsx_writes_formula_looking_values_as_text_not_formulas(value):
    data = to_xlsx([[value, *[""] * 22]])
    cell = load_workbook(io.BytesIO(data))["Sheet1"]["A2"]
    assert cell.value == value
    assert cell.data_type == "s"
    sheet_xml = zipfile.ZipFile(io.BytesIO(data)).read("xl/worksheets/sheet1.xml").decode()
    assert "<f>" not in sheet_xml and "<f " not in sheet_xml


def test_json_payload_has_the_columns_the_rows_and_the_count():
    rows = pivot_rows([Row("farming", "kn", FARMING)])
    payload = to_json_payload("abc", rows)
    assert payload == {"export_id": "abc", "count": 1, "columns": list(TEMPLATE_HEADERS), "rows": rows}


def test_csv_and_json_carry_the_same_content():
    rows = pivot_rows([Row("farming", "kn", FARMING), Row("farming", "kn", "ಕೃಷಿ"), Row("water", "hi", "पानी")])
    csv_rows = list(csv.reader(io.StringIO(to_csv(rows).decode("utf-8-sig"))))
    payload = to_json_payload("x", rows)
    assert csv_rows[0] == payload["columns"]
    assert csv_rows[1:] == payload["rows"]


def test_media_types():
    assert XLSX_MEDIA_TYPE == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert CSV_MEDIA_TYPE == "text/csv"


# ---- values a spreadsheet file cannot hold must not break the export
BAD_VALUES = ["a\x00b", "a\x01b", "a\ud800b", "a\uffffb", "a\ufdd0b", "x" * 40_000]


@pytest.mark.parametrize("value", BAD_VALUES)
def test_xlsx_never_fails_on_a_value_openpyxl_cannot_store(value):
    cell = load_workbook(io.BytesIO(to_xlsx([[value, *[""] * 22]])))["Sheet1"]["A2"]
    assert cell.value is not None and len(cell.value) <= 32767
    assert "\x00" not in cell.value and "\ud800" not in cell.value


def test_xlsx_replaces_the_bad_characters_by_the_replacement_character_and_keeps_the_rest():
    cell = load_workbook(io.BytesIO(to_xlsx([["a\x00b\ud800c\uffffd\ne", *[""] * 22]])))["Sheet1"]["A2"]
    assert cell.value == "a\ufffdb\ufffdc\ufffdd\ne"


def test_csv_and_json_take_the_same_precaution_and_stay_equal():
    rows = [["a\x00b\ud800", *[""] * 22]]
    parsed = list(csv.reader(io.StringIO(to_csv(rows).decode("utf-8-sig"))))
    assert parsed[1][0] == "a\ufffdb\ufffd" == to_json_payload("x", rows)["rows"][0][0]
