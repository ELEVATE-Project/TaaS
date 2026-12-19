"""
The export of glossary entries in the Bhashini template format (plan 6.3.1): a pivot of entries into rows, and the xlsx, csv and json forms.

The template has one column per language and one row per English term. Everything written is a plain string. Spreadsheet formula
injection is prevented per form:
- xlsx: every cell is written with its data type forced to string, so Excel never reads a cell as a formula;
- csv: a cell that starts with = + - @ (or a tab or carriage return) gets a single quote prepended, the first remedy of the OWASP CSV
  injection guidance. A tab prefix would also work, but it silently changes the data in a way that is invisible when checked by eye;
- json: not read by a spreadsheet, so values are written as they are.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import unicodedata
import uuid
from collections import defaultdict
from collections.abc import Sequence
from typing import Protocol

from openpyxl import Workbook

from translation_service.glossary.languages import ENTRY_LANGUAGES, TEMPLATE_HEADERS
from translation_service.glossary.rules import is_noncharacter

# Fixed forever: export ids are uuid5 values under this namespace, so the same content always gets the same id.
EXPORT_NAMESPACE = uuid.UUID("6f1d0c5e-3b9a-4f57-9a0e-5c1f2d7b8a41")
XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
CSV_MEDIA_TYPE = "text/csv"                           # Starlette adds the charset
SHEET_NAME = "Sheet1"
EXCEL_CELL_LIMIT = 32767
FORMULA_TRIGGERS = ("=", "+", "-", "@", "\t", "\r")
_CSV_BOM = "﻿"                                   # lets Excel and other spreadsheet tools read the Indic text as UTF-8


class ExportableEntry(Protocol):
    id: object
    english_term: str
    language: str
    native_term: str
    created_at: dt.datetime
    updated_at: dt.datetime


def export_id_for(tenant_id: str, status: str, entries: Sequence[ExportableEntry]) -> uuid.UUID:
    """
    The id of an export, derived from what is exported (tenant, status filter and the id and last update of every entry).

    Exporting unchanged content again gives the same id, so the file that reached Bhashini can be confirmed whichever download it was.
    Changing any entry (its `updated_at` moves with every change except an export) gives a new id: only the latest content of an entry can
    be confirmed.
    """
    pairs = sorted(f"{entry.id}:{entry.updated_at.astimezone(dt.timezone.utc).isoformat()}" for entry in entries)
    return uuid.uuid5(EXPORT_NAMESPACE, "\n".join([tenant_id, status, *pairs]))


def pivot_rows(entries: Sequence[ExportableEntry]) -> list[list[str]]:
    """
    One row per English term (grouped ignoring case, the first spelling seen wins) with the native term in the language column.

    Groups are ordered by English term (case ignored) and the terms of a group by creation time, so the file is the same for the same
    entries. See `rows_for_group` for the rule that applies when a language has several terms.
    """
    groups: dict[str, list[ExportableEntry]] = defaultdict(list)
    for entry in sorted(entries, key=lambda e: (e.english_term.casefold(), e.created_at, str(e.id))):
        groups[entry.english_term.casefold()].append(entry)
    rows: list[list[str]] = []
    for group in groups.values():
        rows.extend(rows_for_group(group))
    return rows


def rows_for_group(group: Sequence[ExportableEntry]) -> list[list[str]]:
    """
    The rows of one English term. INTERIM RULE until the Bhashini team says how they want several native terms for one English term in
    the same language: write extra rows that repeat the English term. This is the only place that decides it; change it here.
    """
    english = group[0].english_term
    by_language: dict[str, list[str]] = {code: [] for code in ENTRY_LANGUAGES}
    for entry in group:
        by_language[entry.language].append(entry.native_term)
    row_count = max(len(terms) for terms in by_language.values())
    rows = []
    for index in range(max(row_count, 1)):
        row = [english]
        for code in ENTRY_LANGUAGES:
            terms = by_language[code]
            row.append(terms[index] if index < len(terms) else "")
        rows.append(row)
    return rows


def storable(value: str) -> str:
    """
    The value with every character a spreadsheet file or UTF-8 cannot hold replaced by U+FFFD: control characters (a tab, a line break and
    a carriage return stay), lone surrogates and noncharacters, and anything past the 32767 characters of an Excel cell. Entries are
    validated when they are written, so this only matters for a row that predates the rule; it must never turn the whole export into a 500.
    """
    cleaned = "".join(
        "\ufffd" if (unicodedata.category(char) == "Cs" or is_noncharacter(char)
                     or (unicodedata.category(char) == "Cc" and char not in "\t\n\r")) else char
        for char in value)
    return cleaned[:EXCEL_CELL_LIMIT]


def protect_csv_cell(value: str) -> str:
    return "'" + value if value.startswith(FORMULA_TRIGGERS) else value


def to_csv(rows: Sequence[Sequence[str]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(TEMPLATE_HEADERS)
    for row in rows:
        writer.writerow([protect_csv_cell(storable(cell)) for cell in row])
    return (_CSV_BOM + buffer.getvalue()).encode("utf-8")


def to_xlsx(rows: Sequence[Sequence[str]]) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = SHEET_NAME
    for row_index, values in enumerate([TEMPLATE_HEADERS, *rows], start=1):
        for column_index, value in enumerate(values, start=1):
            if len(value) == 0:
                continue
            cell = sheet.cell(row=row_index, column=column_index, value=storable(value))
            cell.data_type = "s"                      # openpyxl turns a value that starts with "=" into a formula unless told otherwise
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def to_json_payload(export_id: str, rows: Sequence[Sequence[str]]) -> dict[str, object]:
    return {"export_id": export_id, "count": len(rows), "columns": list(TEMPLATE_HEADERS),
            "rows": [[storable(cell) for cell in row] for row in rows]}
