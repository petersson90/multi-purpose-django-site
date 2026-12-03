"""Reading bank and card files and turning them into transactions.

Plain functions with no request handling, so they are easy to test and reuse. The flow is:

    read_rows()        file on disk -> list of raw rows (CSV or XLSX)
    extract_table()    pick the header row -> Table(headers, data rows)
    parse_rows()       apply a Mapping (which column is the date, amount, ...) -> ParsedRow list
    classify()         mark rows that are already in the database as duplicates
    run_import()       save the new rows as Transactions in one ImportBatch
"""
import csv
import hashlib
import io
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from django.db import transaction as db_transaction

from .models import ImportBatch, Transaction
from .parsing import parse_amount

ALLOWED_EXTENSIONS = {'.csv', '.txt', '.xlsx'}
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
Date = date  # ParsedRow has a field called `date`, which would shadow the type in its body


class ImportFileError(Exception):
    """The file could not be read; the message is safe to show to the user."""


# --- Reading files ----------------------------------------------------------------------


def read_rows(path):
    """Return every row of the file as a list of cell values (strings, or numbers/dates for XLSX)."""
    suffix = Path(path).suffix.lower()
    if suffix == '.xlsx':
        return _read_xlsx(path)
    if suffix in {'.csv', '.txt'}:
        return _read_csv(path)
    raise ImportFileError('Unsupported file type. Upload a .csv or .xlsx file.')


def _read_xlsx(path):
    import openpyxl
    from openpyxl.utils.exceptions import InvalidFileException

    try:
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except (InvalidFileException, OSError, KeyError, ValueError) as exc:
        raise ImportFileError('This does not look like a valid .xlsx file.') from exc
    except Exception as exc:  # zipfile.BadZipFile and friends
        raise ImportFileError('This does not look like a valid .xlsx file.') from exc
    try:
        sheet = workbook.active
        return [list(row) for row in sheet.iter_rows(values_only=True)]
    finally:
        workbook.close()


def _decode(data):
    # utf-8-sig first (also strips a BOM). Many older Swedish bank exports are Windows-1252.
    for encoding in ('utf-8-sig', 'cp1252'):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode('latin-1')


def _sniff_delimiter(text):
    """Pick the delimiter that splits most lines into the same number of fields.

    Counting how *consistent* the split is (rather than how many fields it makes) keeps a
    semicolon file with decimal commas from being mistaken for a comma file, and ignores a
    one-cell title line above the header.
    """
    lines = text[:30000].splitlines()[:60]
    best, best_score = ',', 0
    for delimiter in (',', ';', '\t', '|'):
        counts = Counter(len(row) for row in csv.reader(lines, delimiter=delimiter) if len(row) > 1)
        score = max(counts.values(), default=0)
        if score > best_score:
            best, best_score = delimiter, score
    return best


def _read_csv(path):
    text = _decode(Path(path).read_bytes())
    try:
        reader = csv.reader(io.StringIO(text, newline=''), delimiter=_sniff_delimiter(text))
        return [[cell.strip() for cell in row] for row in reader]
    except csv.Error as exc:
        raise ImportFileError(f'Could not read the CSV file: {exc}') from exc


# --- Finding the table ------------------------------------------------------------------


@dataclass
class Table:
    headers: list
    rows: list  # [(row number in the file, [cells])]


def _filled(row):
    return sum(1 for cell in row if cell not in (None, ''))


def guess_header_row(rows):
    """1-based number of the first row that is about as wide as the widest of the first 30.

    Skips title lines such as '* Transaktioner Period 2025-01-01 ...' above the real header.
    """
    widths = [_filled(row) for row in rows[:30]]
    if not widths or max(widths) == 0:
        return 1
    threshold = max(2, math.ceil(0.8 * max(widths)))
    for index, width in enumerate(widths):
        if width >= threshold:
            return index + 1
    return 1


def extract_table(rows, header_row):
    if not 1 <= header_row <= len(rows):
        raise ImportFileError(f'The file has {len(rows)} rows, so row {header_row} cannot be the header.')
    headers, seen = [], Counter()
    for position, cell in enumerate(rows[header_row - 1], start=1):
        name = str(cell).strip() if cell not in (None, '') else f'Column {position}'
        seen[name] += 1
        headers.append(name if seen[name] == 1 else f'{name} ({seen[name]})')
    data = [
        (number, list(row))
        for number, row in enumerate(rows[header_row:], start=header_row + 1)
        if _filled(row)
    ]
    return Table(headers=headers, rows=data)


# --- Column mapping ---------------------------------------------------------------------


@dataclass
class Mapping:
    date_column: str
    description_column: str
    amount_column: str = ''
    debit_column: str = ''
    credit_column: str = ''
    balance_column: str = ''
    date_format: str = 'auto'
    decimal_separator: str = 'auto'
    invert_sign: bool = False

    COLUMN_FIELDS = (
        'date_column',
        'description_column',
        'amount_column',
        'debit_column',
        'credit_column',
        'balance_column',
    )

    @classmethod
    def from_profile(cls, profile):
        return cls(**{name: getattr(profile, name) for name in cls.__dataclass_fields__})

    def used_columns(self):
        return [getattr(self, name) for name in self.COLUMN_FIELDS if getattr(self, name)]


def _normalise_header(text):
    # Keep ASCII letters only, so 'Bokföringsdag' and a mis-encoded 'Bokf?ringsdag' compare equal.
    return re.sub(r'[^a-z]', '', str(text).lower())


# Best guesses first. Exact header matches are tried before 'contains' matches.
_GUESSES = {
    'date_column': (['transaktionsdag', 'transactiondate', 'datum', 'date', 'bokfringsdag', 'bookdate'], []),
    'description_column': (['beskrivning', 'text', 'description', 'meddelande', 'mottagare', 'referens'], ['beskrivning', 'description']),
    'amount_column': (['belopp', 'amount', 'summa'], ['belopp']),
    'balance_column': (['saldo', 'balance', 'bokfrtsaldo'], ['saldo', 'balance']),
}


def guess_mapping(headers):
    """Suggest a column for each field from common Swedish and English header names."""
    normalised = {header: _normalise_header(header) for header in headers}
    guess = {}
    for field_name, (exact, contains) in _GUESSES.items():
        found = next((h for key in exact for h, n in normalised.items() if n == key), '')
        if not found:
            found = next((h for key in contains for h, n in normalised.items() if key in n), '')
        guess[field_name] = found
    return guess


# --- Parsing values ---------------------------------------------------------------------


def parse_date(value, date_format='auto'):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = '' if value is None else str(value).strip()
    if not text:
        raise ValueError('missing date')
    if date_format == 'auto':
        match = re.match(r'^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)', text)
        if not match:
            raise ValueError(f'unrecognised date {text!r}; choose the date format')
        try:
            return date(*(int(part) for part in match.groups()))
        except ValueError:
            raise ValueError(f'invalid date {text!r}') from None
    try:
        return datetime.strptime(re.split(r'[ T]', text)[0], date_format).date()
    except ValueError:
        raise ValueError(f'date {text!r} does not match the chosen format') from None


def _json_safe(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


@dataclass
class ParsedRow:
    line: int
    date: Date | None = None
    description: str = ''
    amount: Decimal | None = None
    balance: Decimal | None = None
    raw: dict = field(default_factory=dict)
    error: str = ''
    status: str = 'new'  # new | duplicate | error
    fingerprint: str = ''


def parse_rows(table, mapping):
    """Apply the mapping to every data row. Rows that cannot be read get status 'error'."""
    missing = [name for name in mapping.used_columns() if name not in table.headers]
    if missing:
        raise ImportFileError('Column not found in the file: ' + ', '.join(missing))
    position = {name: i for i, name in enumerate(table.headers)}

    def cell(row, column):
        if not column or position[column] >= len(row):
            return None
        return row[position[column]]

    parsed = []
    for number, row in table.rows:
        item = ParsedRow(line=number, raw={h: _json_safe(row[i]) if i < len(row) else None for h, i in position.items()})
        try:
            item.date = parse_date(cell(row, mapping.date_column), mapping.date_format)
            description = cell(row, mapping.description_column)
            item.description = re.sub(r'\s+', ' ', str(description or '')).strip()[:500]
            if mapping.amount_column:
                amount = parse_amount(cell(row, mapping.amount_column), mapping.decimal_separator)
            else:
                credit = parse_amount(cell(row, mapping.credit_column), mapping.decimal_separator)
                debit = parse_amount(cell(row, mapping.debit_column), mapping.decimal_separator)
                amount = None if credit is None and debit is None else abs(credit or 0) - abs(debit or 0)
            if amount is None:
                raise ValueError('missing amount')
            item.amount = -amount if mapping.invert_sign else amount
            item.balance = parse_amount(cell(row, mapping.balance_column), mapping.decimal_separator)
        except ValueError as exc:
            item.error, item.status = str(exc), 'error'
        parsed.append(item)
    return parsed


# --- Duplicate detection ----------------------------------------------------------------


def fingerprint(account_id, row, occurrence):
    """Stable identity of a posting, used to skip it when the same file (or an overlapping one)
    is imported again.

    Real statements contain genuinely identical postings (two 30 kr Swish payments on the same
    day), so identical rows are told apart by their occurrence number within the file: the first
    gets #0, the second #1, and so on. A saved balance column makes the identity even sharper.
    """
    text = re.sub(r'\s+', ' ', row.description).casefold()
    base = '|'.join([str(account_id), row.date.isoformat(), str(row.amount), text, str(row.balance or '')])
    return hashlib.sha256(f'{base}|{occurrence}'.encode()).hexdigest()


def classify(account, rows):
    """Set each row's fingerprint, and mark rows already stored for this account as duplicates."""
    seen = Counter()
    valid = [row for row in rows if row.status != 'error']
    for row in valid:
        key = (row.date, row.amount, row.description.casefold(), row.balance)
        row.fingerprint = fingerprint(account.pk, row, seen[key])
        seen[key] += 1
    if not valid:
        return rows
    first, last = min(r.date for r in valid), max(r.date for r in valid)
    existing = set(
        Transaction.objects.filter(account=account, date__range=(first, last)).values_list('fingerprint', flat=True)
    )
    for row in valid:
        if row.fingerprint in existing:
            row.status = 'duplicate'
    return rows


def summarise(rows):
    counts = Counter(row.status for row in rows)
    return {'total': len(rows), 'new': counts['new'], 'duplicate': counts['duplicate'], 'error': counts['error']}


@db_transaction.atomic
def run_import(account, rows, filename, profile=None):
    """Save the rows still marked 'new' as transactions, grouped in one ImportBatch."""
    counts = summarise(rows)
    batch = ImportBatch.objects.create(
        account=account,
        profile=profile,
        filename=filename[:255],
        rows_in_file=counts['total'],
        rows_imported=counts['new'],
        rows_duplicate=counts['duplicate'],
        rows_error=counts['error'],
    )
    Transaction.objects.bulk_create(
        [
            Transaction(
                account=account,
                date=row.date,
                description=row.description,
                amount=row.amount,
                balance=row.balance,
                fingerprint=row.fingerprint,
                raw=row.raw,
                batch=batch,
            )
            for row in rows
            if row.status == 'new'
        ],
        batch_size=500,
    )
    return batch
