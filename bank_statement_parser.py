"""Frost Bank PDF statement parser (Laynes Intelligence, bank import phase 1).

Pure parsing and validation: no database, no network, no AI/OCR service. The PDF
is opened read-only by poppler's ``pdftotext -tsv`` (a local binary, run without a
shell, with a timeout) which returns every word with its page and bounding box.
Frost statements are printed in a monospaced font, so word x-positions give exact
columns; nothing is inferred from the file or folder name.

Money is ``decimal.Decimal`` end to end. A statement is VERIFIED only when every
mandatory check in ``validate`` passes; anything the parser does not positively
recognise makes the statement REVIEW_REQUIRED instead of being guessed.

SECURITY: ``ParsedStatement`` holds the full account number in memory only (to
compare pages and to derive a keyed fingerprint). It is never logged, never put in
an issue message and never written anywhere by this module. Issue messages carry
codes, page numbers and counts only -- no amounts, names or descriptions.
"""
from __future__ import annotations

import csv
import dataclasses
import datetime as dt
import hashlib
import hmac
import io
import re
import subprocess
from collections import defaultdict
from decimal import Decimal

PARSER_VERSION = "frost-1.0.0"
BANK_NAME = "Frost Bank"
CURRENCY = "USD"
PDFTOTEXT = "/usr/bin/pdftotext"
PDFTOTEXT_TIMEOUT = 60

# Section titles printed between dashed rules.
SEC_DEPOSITS = "DEPOSITS/CREDITS"
SEC_OTHER_DEBITS = "OTHER WITHDRAWALS/DEBITS"
SEC_CHECKS = "CHECKS PAID"
SEC_DAILY = "DAILY BALANCE"
KNOWN_SECTIONS = {SEC_DEPOSITS, SEC_OTHER_DEBITS, SEC_CHECKS, SEC_DAILY}

# The bank's own TRANSACTION column codes. Category is assigned ONLY from this
# table (the bank's classification), never from free-text descriptions.
TYPE_CATEGORY = {
    "ANALYSIS CHARGE": "BANK_FEE",
    "SERVICE CHARGE/FEE": "BANK_FEE",
    "OVERDRAFT FEE": "BANK_FEE",
    "RETURN ITEM CHARGE": "BANK_FEE",
    "TREASURY MGMT SVCS": "BANK_FEE",
    "INTEREST PAID": "INTEREST",
    "ACCOUNT TRANSFER": "TRANSFER",
    "FROST CONNECT TRANSFER": "TRANSFER",
    "WIRE TRANSFER": "WIRE",
    "LOAN PAYMENT": "LOAN_PAYMENT",
    "RETURN ITEM": "RETURNED_ITEM",
    "TELLER DEPOSIT": "TELLER_DEPOSIT",
    "WIRE TRANSFER CHARGE": "BANK_FEE",
    "STOP PAY FEE": "BANK_FEE",
    "FC STOP PAY FEE": "BANK_FEE",
    "CHECK PRINTING FEE": "BANK_FEE",
    "OVERDRAFT REFUND": "FEE_REFUND",
    "ELECTRONIC RETURN ITEM": "RETURNED_ITEM",
    "ACH RETURN ITEM GEN": "RETURNED_ITEM",
    "MISC DEBIT": None,
    "CHECK ADJUSTMENTS": None,
    "ELECTRONIC DEPOSIT": None,
    "ELECTRONIC DEBIT": None,
    "ACH ORIGINATION DEBITS": None,
}
# Codes seen in each direction in the supplied statements. A code outside its
# direction's set is not guessed: the statement goes to REVIEW_REQUIRED.
CREDIT_TYPES = {"ACCOUNT TRANSFER", "ELECTRONIC DEPOSIT", "FROST CONNECT TRANSFER",
                "INTEREST PAID", "WIRE TRANSFER", "TELLER DEPOSIT", "OVERDRAFT REFUND",
                "ELECTRONIC RETURN ITEM"}
DEBIT_TYPES = {"ACCOUNT TRANSFER", "ACH ORIGINATION DEBITS", "ANALYSIS CHARGE",
               "ELECTRONIC DEBIT", "FROST CONNECT TRANSFER", "LOAN PAYMENT",
               "OVERDRAFT FEE", "RETURN ITEM", "RETURN ITEM CHARGE",
               "SERVICE CHARGE/FEE", "TREASURY MGMT SVCS", "WIRE TRANSFER",
               "WIRE TRANSFER CHARGE", "STOP PAY FEE", "FC STOP PAY FEE",
               "CHECK PRINTING FEE", "ACH RETURN ITEM GEN", "MISC DEBIT", "CHECK ADJUSTMENTS"}

_AMOUNT = re.compile(r"^(\d{1,3}(?:,\d{3})*)?\.\d{2}$")
_MMDD = re.compile(r"^(\d{2})-(\d{2})$")
_ISSUED = re.compile(r"^(\d{2})-(\d{2})-(\d{4})$")
_COUNTERPARTY = re.compile(r"\b(?:FROM|TO) ACCOUNT x{3,}(\d{4})\b")
_LONG_DIGITS = re.compile(r"\d{6,}")


class StatementError(Exception):
    """Unreadable input. ``code`` is safe to log; there is never a data payload."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclasses.dataclass
class Word:
    x0: float
    x1: float
    text: str


@dataclasses.dataclass
class Line:
    page: int
    y: float
    words: list

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)


@dataclasses.dataclass
class Transaction:
    seq: int
    section: str
    txn_date: dt.date
    direction: str                 # CREDIT | DEBIT
    amount: Decimal                # >= 0 as printed (the bank prints some 0.00 items)
    transaction_type: str
    description: str               # display text, long digit runs masked
    category: str | None
    check_number: str | None
    counterparty_suffix: str | None
    page: int
    source_text: str               # original printed line segment (audit only)

    @property
    def credit(self) -> Decimal | None:
        return self.amount if self.direction == "CREDIT" else None

    @property
    def debit(self) -> Decimal | None:
        return self.amount if self.direction == "DEBIT" else None

    @property
    def signed_amount(self) -> Decimal:
        return self.amount if self.direction == "CREDIT" else -self.amount


@dataclasses.dataclass
class Issue:
    code: str
    page: int | None = None
    detail: str = ""               # codes/counts only, never data values


@dataclasses.dataclass
class ParsedStatement:
    source_path: str
    file_sha256: str
    page_count: int = 0
    bank_name: str = BANK_NAME
    currency: str = CURRENCY
    product: str | None = None
    account_number: str | None = None        # IN MEMORY ONLY
    legal_entity: str | None = None
    dba_names: list = dataclasses.field(default_factory=list)
    statement_issued: dt.date | None = None
    period_start: dt.date | None = None
    period_end: dt.date | None = None
    opening_balance: Decimal | None = None
    closing_balance: Decimal | None = None
    total_credits: Decimal | None = None
    total_debits: Decimal | None = None
    credit_count: int | None = None          # bank's printed item counts (NOT money)
    debit_count: int | None = None
    transactions: list = dataclasses.field(default_factory=list)
    daily_balances: list = dataclasses.field(default_factory=list)   # (date, Decimal)
    post_cutoff_items: int = 0               # month-end bank items dated after issue date
    issues: list = dataclasses.field(default_factory=list)
    checks: dict = dataclasses.field(default_factory=dict)           # name -> bool

    # -- derived ---------------------------------------------------------
    @property
    def account_suffix(self) -> str | None:
        return self.account_number[-4:] if self.account_number else None

    @property
    def masked_account(self) -> str | None:
        return f"xxxxx{self.account_suffix}" if self.account_number else None

    @property
    def fees_total(self) -> Decimal:
        return sum((t.amount for t in self.transactions
                    if t.direction == "DEBIT" and t.category == "BANK_FEE"), Decimal("0"))

    @property
    def txn_credit_total(self) -> Decimal:
        return sum((t.amount for t in self.transactions if t.direction == "CREDIT"), Decimal("0"))

    @property
    def txn_debit_total(self) -> Decimal:
        return sum((t.amount for t in self.transactions if t.direction == "DEBIT"), Decimal("0"))

    @property
    def status(self) -> str:
        if self.issues or not self.checks or not all(self.checks.values()):
            return "REVIEW_REQUIRED"
        return "VERIFIED"

    def account_fingerprint(self, key: bytes) -> str | None:
        """Keyed HMAC of bank + full number: stable identity without storing the number."""
        if not self.account_number:
            return None
        return hmac.new(key, f"{self.bank_name}|{self.account_number}".encode(),
                        hashlib.sha256).hexdigest()

    def issue(self, code, page=None, detail=""):
        self.issues.append(Issue(code, page, detail))


# ---------------------------------------------------------------------------
# Low level: read words
# ---------------------------------------------------------------------------
def file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_lines(path: str, runner=subprocess.run) -> tuple[list, int]:
    """Return (lines, page_count). Lines are grouped by page and text baseline."""
    try:
        proc = runner([PDFTOTEXT, "-q", "-tsv", path, "-"], capture_output=True,
                      timeout=PDFTOTEXT_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        raise StatementError("PDF_TIMEOUT") from None
    if proc.returncode != 0:
        raise StatementError("PDF_UNREADABLE")
    text = proc.stdout.decode("utf-8", errors="replace")
    rows = csv.DictReader(io.StringIO(text), delimiter="\t", quoting=csv.QUOTE_NONE)
    pages = set()
    grouped = defaultdict(list)
    try:
        for r in rows:
            page = int(r["page_num"])
            if r["level"] == "1":
                pages.add(page)
            if r["level"] != "5":
                continue
            word = r["text"]
            if not word or word.startswith("###"):
                continue
            x0, top = float(r["left"]), float(r["top"])
            x1, bottom = x0 + float(r["width"]), top + float(r["height"])
            grouped[(page, round(bottom))].append(Word(x0, x1, word))
    except (KeyError, ValueError, TypeError):
        raise StatementError("PDF_TEXT_MALFORMED") from None
    lines = [Line(p, y, sorted(ws, key=lambda w: w.x0))
             for (p, y), ws in sorted(grouped.items())]
    return lines, len(pages)


def _amount(tok: str) -> Decimal | None:
    return Decimal(tok.replace(",", "")) if _AMOUNT.match(tok) else None


def _balance(tokens: list) -> Decimal | None:
    """'1,234.56' | '12.00-' | '12.00-OD' | '12.00-', 'OD' -> Decimal (negative when '-')."""
    s = "".join(tokens)
    neg = False
    if s.endswith("OD"):
        s = s[:-2]
        if not s.endswith("-"):
            return None             # OD marker without a minus sign: not understood
    if s.endswith("-"):
        neg, s = True, s[:-1]
    v = _amount(s)
    if v is None:
        return None
    return -v if neg else v


def _mask_digits(s: str) -> str:
    return _LONG_DIGITS.sub(lambda m: "x" * (len(m.group()) - 4) + m.group()[-4:], s)


# ---------------------------------------------------------------------------
# Statement parser
# ---------------------------------------------------------------------------
def parse_pdf(path: str, runner=subprocess.run) -> ParsedStatement:
    st = ParsedStatement(source_path=path, file_sha256=file_sha256(path))
    try:
        lines, st.page_count = read_lines(path, runner)
    except StatementError as e:
        st.issue(e.code)
        return st
    if not lines:
        st.issue("NO_EXTRACTABLE_TEXT", detail="OCR would be required")
        return st
    parse_lines(st, lines)
    validate(st)
    return st


def parse_lines(st: ParsedStatement, lines: list) -> None:
    _parse_header(st, lines)
    if st.statement_issued is None:
        return
    _parse_body(st, lines)


def _parse_header(st, lines):
    joined = [(ln, ln.text) for ln in lines]
    # Frost letterhead: the bank is identified by the statement text, not the filename.
    if not any("Member FDIC" in t and "Houston, Texas" in t for _, t in joined) or \
            not any(re.search(r"\bFROST\b", t) for _, t in joined):
        st.issue("UNRECOGNIZED_BANK_LAYOUT")
        return

    issued = set()
    page_marks = {}
    for i, (ln, t) in enumerate(joined):
        if t.strip() == "STATEMENT ISSUED" and i + 1 < len(joined):
            # The date line may also carry a short numeric insert marker (seen
            # as '1' on some 2026-03 statements). Exactly one date is required.
            toks = [w.text for w in joined[i + 1][0].words]
            dates = [m for m in map(_ISSUED.match, toks) if m]
            others = [x for x in toks if not _ISSUED.match(x)]
            if len(dates) == 1 and all(x.isdigit() and len(x) <= 3 for x in others):
                m = dates[0]
                issued.add(dt.date(int(m.group(3)), int(m.group(1)), int(m.group(2))))
        m = re.fullmatch(r"Page (\d+) of (\d+)", t.strip())
        if m:
            page_marks[ln.page] = (int(m.group(1)), int(m.group(2)))
    if len(issued) != 1:
        st.issue("STATEMENT_DATE_MISSING" if not issued else "STATEMENT_DATE_INCONSISTENT")
        return
    st.statement_issued = st.period_end = issued.pop()

    # Every physical page must carry "Page n of N" with n == its own index and one N.
    # Physical pages after the last numbered page are allowed only when they
    # carry no text at all (Frost appends a blank/image-only sheet to some PDFs).
    totals = {tot for _, tot in page_marks.values()}
    declared = totals.pop() if len(totals) == 1 else None
    text_pages = {ln.page for ln in lines}
    if (declared is None or declared > st.page_count
            or sorted(page_marks) != list(range(1, declared + 1))
            or any(n != p for p, (n, _) in page_marks.items())
            or any(p > declared for p in text_pages)):
        st.issue("PAGE_SEQUENCE_INCONSISTENT")

    # Account line(s): "<PRODUCT> : ACCOUNT NO. <nn> <nnnnnnn> [(CONTINUED)]".
    numbers = set()
    products = set()
    for i, (ln, t) in enumerate(joined):
        if "ACCOUNT NO." not in t or ":" not in t:
            continue
        words = [w.text for w in ln.words if not re.fullmatch(r"[_¬|]+", w.text)]
        txt = " ".join(words)
        m = re.search(r"^(.*?)\s*:\s*ACCOUNT NO\.\s*([\d ]*?)\s*(\(CONTINUED\))?$", txt)
        if not m:
            st.issue("ACCOUNT_LINE_UNRECOGNIZED", ln.page)
            continue
        products.add(re.sub(r"\s+", " ", m.group(1)).strip())
        digits = m.group(2).replace(" ", "")
        nxt = joined[i + 1][1].strip() if i + 1 < len(joined) else ""
        m2 = re.match(r"^(\d[\d ]*?)\s*(\(CONTINUED\))?$", nxt)
        if m2 and joined[i + 1][0].page == ln.page:
            digits += m2.group(1).replace(" ", "")
        if not re.fullmatch(r"\d{6,17}", digits):
            st.issue("ACCOUNT_NUMBER_UNREADABLE", ln.page)
            continue
        numbers.add(digits)
    if len(numbers) != 1:
        st.issue("ACCOUNT_NUMBER_MISSING" if not numbers else "MULTIPLE_ACCOUNTS_IN_PDF",
                 detail=f"distinct={len(numbers)}")
    else:
        st.account_number = numbers.pop()
    if len(products) == 1:
        st.product = products.pop()
    elif products:
        st.issue("ACCOUNT_PRODUCT_INCONSISTENT")

    # Legal entity: page 1, left-hand name block between "Page 1 of N" and the
    # street address. DBA lines are kept separately.
    p1 = [ln for ln in lines if ln.page == 1]
    start = next((i for i, ln in enumerate(p1)
                  if re.fullmatch(r"Page 1 of \d+", ln.text.strip())), None)
    block = []
    for ln in p1[start + 1:] if start is not None else []:
        ws = [w for w in ln.words if w.x0 < 300 and set(w.text) != {">"}]
        if ws:
            block.append(ws)
        if "ACCOUNT NO." in ln.text:
            break
    # The address block is left-aligned; a mailing sort code (e.g. '001') may be
    # printed to the LEFT of that column on the first line. Use the column most
    # lines start at, and ignore words left of it.
    starts = [round(ws[0].x0) for ws in block]
    col = max(set(starts), key=starts.count) if starts else 0
    names = []
    for ws in block:
        left = " ".join(w.text for w in ws if w.x0 >= col - 6).strip()
        if not left:
            continue
        if re.match(r"^(\d|P\.?O\.? BOX|STE\b|SUITE\b)", left) or "ACCOUNT NO." in left \
                or left.startswith("_"):
            break
        names.append(re.sub(r"\s+", " ", left))
    if not names:
        st.issue("LEGAL_ENTITY_MISSING")
    else:
        st.legal_entity = names[0]
        st.dba_names = [n for n in names[1:] if n.startswith("DBA ")]
        if len(st.dba_names) != len(names) - 1:
            st.issue("LEGAL_ENTITY_UNRECOGNIZED")

    # Summary box: BALANCE LAST STATEMENT | NO. | AMOUNT | NO. | AMOUNT | BALANCE THIS STATEMENT
    hdr = [i for i, (_, t) in enumerate(joined) if t.startswith("BALANCE LAST STATEMENT")]
    if len(hdr) != 1:
        st.issue("SUMMARY_MISSING" if not hdr else "SUMMARY_DUPLICATED")
        return
    row = None
    for ln, t in joined[hdr[0] + 1: hdr[0] + 4]:
        if "|" in t and re.search(r"\d", t):
            row = t
            break
    if row is None:
        st.issue("SUMMARY_MISSING")
        return
    cells = [c.split() for c in row.split("|")]
    if len(cells) != 6:
        st.issue("SUMMARY_UNRECOGNIZED")
        return
    opening, closing = _balance(cells[0]), _balance(cells[5])
    credits = _amount("".join(cells[2])) if len(cells[2]) == 1 else None
    debits = _amount("".join(cells[4])) if len(cells[4]) == 1 else None
    counts = [c[0] if len(c) == 1 and c[0].isdigit() else None for c in (cells[1], cells[3])]
    if None in (opening, closing, credits, debits) or None in counts:
        st.issue("SUMMARY_UNRECOGNIZED")
        return
    st.opening_balance, st.closing_balance = opening, closing
    st.total_credits, st.total_debits = credits, debits
    st.credit_count, st.debit_count = int(counts[0]), int(counts[1])


def _date_in_period(st, mm, dd):
    """MM-DD -> date using the statement end date (Dec items on a Jan statement)."""
    end = st.period_end
    year = end.year if int(mm) <= end.month else end.year - 1
    try:
        return dt.date(year, int(mm), int(dd))
    except ValueError:
        return None


def _split_cols(words, bars):
    """Split words into column groups at the x-positions of the header's '|' marks."""
    groups = [[] for _ in range(len(bars) + 1)]
    for w in words:
        if w.text == "|":
            continue
        idx = sum(1 for b in bars if w.x0 > b)
        groups[idx].append(w)
    return groups


def _parse_body(st, lines):
    section = None
    carry = None             # section open when the previous page ended
    layout = None            # per-section column layout from the "DATE ..." header
    seq = 0
    seen_sections = []
    for ln in lines:
        t = ln.text.strip()
        flat = re.sub(r"\s+", " ", t)
        m = re.fullmatch(r"-{5,} (.+?) -{5,}", flat)
        if m:
            section = m.group(1)
            layout = None
            if section not in KNOWN_SECTIONS:
                st.issue("UNKNOWN_SECTION", ln.page)
                section = "UNKNOWN"
            seen_sections.append(section)
            carry = None
            continue
        # Anything that ends a statement page closes the section.
        if flat.startswith("Please examine your bank statement") or \
                flat.startswith("FOR INFORMATION CALL") or "ACCOUNT NO." in flat:
            if section is not None:
                carry = section
            section, layout = None, None
            continue
        if section is None and carry and flat.startswith("DATE "):
            # A section that runs onto the next page reprints only its column
            # header (no title): it continues the section open at the page break.
            section = carry
        if section is None:
            # Outside a section only boilerplate and image captions are allowed;
            # a dated amount row here would be a transaction we failed to place.
            if re.match(r"^\d{2}-\d{2} +[\d,]*\.\d{2}\b", flat):
                st.issue("TRANSACTION_OUTSIDE_SECTION", ln.page)
            continue
        if section == "UNKNOWN":
            continue
        if flat.startswith("DATE "):
            layout = _layout(section, ln)
            if layout is None:
                st.issue("COLUMN_HEADER_UNRECOGNIZED", ln.page)
            continue
        if flat in ("|", "| |"):
            continue
        if section == SEC_CHECKS and (flat.startswith("* A BREAK IN CHECK")
                                      or flat.startswith("# RECEIVED ELECTRONICALLY")):
            continue
        if layout is None:
            st.issue("ROW_WITHOUT_COLUMN_HEADER", ln.page)
            continue
        try:
            rows = layout(st, ln)
        except _RowError as e:
            st.issue(e.code, ln.page)
            continue
        for row in rows:
            if section == SEC_DAILY:
                st.daily_balances.append(row)
                continue
            seq += 1
            row.seq = seq
            st.transactions.append(row)
    if SEC_DAILY not in seen_sections:
        st.issue("DAILY_BALANCE_MISSING")


class _RowError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _layout(section, header: Line):
    """Return a row parser for this section's column header, or None if unknown."""
    hw = header.words
    names = [w.text for w in hw if w.text != "|"]
    bars = [w.x0 for w in hw if w.text == "|"]
    if section in (SEC_DEPOSITS, SEC_OTHER_DEBITS) and names == \
            ["DATE", "AMOUNT", "TRANSACTION", "DESCRIPTION"] and not bars:
        x_type = next(w.x0 for w in hw if w.text == "TRANSACTION")
        x_desc = next(w.x0 for w in hw if w.text == "DESCRIPTION")
        direction = "CREDIT" if section == SEC_DEPOSITS else "DEBIT"
        return lambda st, ln: [_row_single(st, ln, section, direction, x_type, x_desc)]
    if section == SEC_DEPOSITS and names == ["DATE", "TRANSACTION", "AMOUNT"] * (len(bars) + 1):
        return lambda st, ln: _row_multi(st, ln, section, bars)
    if section == SEC_CHECKS and names == ["DATE", "CHECK", "AMOUNT"] * (len(bars) + 1):
        return lambda st, ln: _row_checks(st, ln, bars)
    if section == SEC_DAILY and names == ["DATE", "BALANCE"] * (len(bars) + 1):
        return lambda st, ln: _row_daily(st, ln, bars)
    return None


def _txn(st, ln, section, direction, date_tok, amount_tok, ttype, desc, words, check=None):
    m = _MMDD.match(date_tok)
    d = _date_in_period(st, *m.groups()) if m else None
    if d is None:
        raise _RowError("TRANSACTION_DATE_UNREADABLE")
    if amount_tok.endswith("-"):
        raise _RowError("UNEXPECTED_NEGATIVE_AMOUNT")
    amt = _amount(amount_tok)
    if amt is None:
        raise _RowError("TRANSACTION_AMOUNT_UNREADABLE")
    allowed = CREDIT_TYPES if direction == "CREDIT" else DEBIT_TYPES
    if section != SEC_CHECKS and ttype not in allowed:
        raise _RowError("UNKNOWN_TRANSACTION_TYPE")
    cp = _COUNTERPARTY.search(desc or "")
    return Transaction(
        seq=0, section=section, txn_date=d, direction=direction, amount=amt,
        transaction_type=ttype, description=_mask_digits(desc or ""),
        category="CHECK" if section == SEC_CHECKS else TYPE_CATEGORY.get(ttype),
        check_number=check, counterparty_suffix=cp.group(1) if cp else None,
        page=ln.page, source_text=" ".join(w.text for w in words))


def _row_single(st, ln, section, direction, x_type, x_desc):
    ws = ln.words
    if len(ws) < 3:
        raise _RowError("TRANSACTION_ROW_UNRECOGNIZED")
    tol = 3.0
    type_w = [w for w in ws[2:] if x_type - tol <= w.x0 < x_desc - tol]
    desc_w = [w for w in ws[2:] if w.x0 >= x_desc - tol]
    if len(type_w) + len(desc_w) != len(ws) - 2 or not type_w or ws[1].x1 > x_type - tol:
        raise _RowError("TRANSACTION_ROW_UNRECOGNIZED")
    if type_w and type_w[-1].x1 > x_desc + tol:
        raise _RowError("TRANSACTION_COLUMNS_OVERLAP")
    ttype = " ".join(w.text for w in type_w)
    desc = " ".join(w.text for w in desc_w)
    return _txn(st, ln, section, direction, ws[0].text, ws[1].text, ttype, desc, ws)


def _row_multi(st, ln, section, bars):
    out = []
    for grp in _split_cols(ln.words, bars):
        if not grp:
            continue
        if len(grp) < 3:
            raise _RowError("TRANSACTION_ROW_UNRECOGNIZED")
        ttype = " ".join(w.text for w in grp[1:-1])
        out.append(_txn(st, ln, section, "CREDIT", grp[0].text, grp[-1].text, ttype, "", grp))
    if not out:
        raise _RowError("TRANSACTION_ROW_UNRECOGNIZED")
    return out


def _row_checks(st, ln, bars):
    out = []
    for grp in _split_cols(ln.words, bars):
        if not grp:
            continue
        toks = [w.text for w in grp]
        middle = toks[1:-1]
        # serial number is optional: an electronically presented item may have none
        number = middle[0] if middle and middle[0].isdigit() else None
        flags = middle[1:] if number else middle
        if len(toks) < 2 or any(f not in ("*", "#") for f in flags):
            raise _RowError("CHECK_ROW_UNRECOGNIZED")
        desc = f"CHECK {number}" if number else "CHECK (no serial number)"
        if "#" in flags:
            desc += " (electronic image)"
        out.append(_txn(st, ln, SEC_CHECKS, "DEBIT", toks[0], toks[-1], "CHECK", desc, grp,
                        check=number))
    if not out:
        raise _RowError("CHECK_ROW_UNRECOGNIZED")
    return out


def _row_daily(st, ln, bars):
    out = []
    for grp in _split_cols(ln.words, bars):
        if not grp:
            continue
        m = _MMDD.match(grp[0].text)
        d = _date_in_period(st, *m.groups()) if m else None
        bal = _balance([w.text for w in grp[1:]])
        if d is None or bal is None:
            raise _RowError("DAILY_BALANCE_ROW_UNRECOGNIZED")
        out.append((d, bal))
    return out


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
def validate(st: ParsedStatement) -> None:
    c = st.checks
    have_summary = None not in (st.opening_balance, st.closing_balance,
                                st.total_credits, st.total_debits)
    c["file_checksum_recorded"] = bool(re.fullmatch(r"[0-9a-f]{64}", st.file_sha256 or ""))
    c["account_identity_consistent"] = st.account_number is not None and not any(
        i.code in ("MULTIPLE_ACCOUNTS_IN_PDF", "ACCOUNT_NUMBER_UNREADABLE",
                   "ACCOUNT_PRODUCT_INCONSISTENT") for i in st.issues) \
        and st.legal_entity is not None
    c["summary_parsed"] = have_summary
    c["all_rows_recognized"] = not any(i.code.endswith(("UNRECOGNIZED", "UNREADABLE"))
                                       or i.code in ("UNKNOWN_SECTION", "UNKNOWN_TRANSACTION_TYPE",
                                                     "TRANSACTION_OUTSIDE_SECTION",
                                                     "ROW_WITHOUT_COLUMN_HEADER",
                                                     "TRANSACTION_COLUMNS_OVERLAP",
                                                     "UNEXPECTED_NEGATIVE_AMOUNT")
                                       for i in st.issues)
    if have_summary:
        # 1. opening + credits - debits = closing (statement's own totals)
        c["summary_balances"] = (st.opening_balance + st.total_credits - st.total_debits
                                 == st.closing_balance)
        # 2. extracted transactions add up to the printed totals (money, not counts)
        c["credits_match_summary"] = st.txn_credit_total == st.total_credits
        c["debits_match_summary"] = st.txn_debit_total == st.total_debits
    else:
        c["summary_balances"] = c["credits_match_summary"] = c["debits_match_summary"] = False

    # 3. period: start = day after the opening daily-balance date (the previous
    # statement date). Every transaction must fall inside (start .. end].
    # Printed column-major; order by date (stable, so a repeated opening date
    # keeps the opening entry first).
    st.daily_balances.sort(key=lambda r: r[0])
    db = st.daily_balances
    # A new account's first statement prints the opening day twice: the opening
    # (zero) balance, then that day's closing balance. Accepted only in exactly
    # that shape; any other repeated date is an error.
    opening_day = (len(db) >= 2 and db[0][0] == db[1][0] and st.opening_balance == 0
                   and db[0][1] == 0)
    dated = [d for d, _ in (db[1:] if opening_day else db)]
    if len(set(dated)) != len(dated):
        st.issue("DAILY_BALANCE_DUPLICATE_DATE")
    period_ok = False
    late = []
    if db and st.statement_issued and have_summary:
        first_date, first_bal = db[0]
        st.period_start = first_date if opening_day else first_date + dt.timedelta(days=1)
        issued = st.statement_issued
        # Month-end items: when the month ends on a non-business day Frost cuts
        # the statement on the last business day but dates its own month-end
        # fee/interest postings on the calendar month-end, inside this cycle's
        # totals and closing balance. Accepted ONLY when bank-generated
        # (BANK_FEE / INTEREST), same month, at most 3 days after the cut-off.
        late = [t for t in st.transactions if t.txn_date > issued]
        late_ok = all(t.category in ("BANK_FEE", "INTEREST")
                      and t.txn_date.month == issued.month
                      and (t.txn_date - issued).days <= 3 for t in late)
        st.period_end = max([issued] + [t.txn_date for t in late])
        span = (st.period_end - st.period_start).days + 1
        period_ok = (late_ok and first_bal == st.opening_balance
                     and (1 if opening_day else 20) <= span <= 40
                     and all(st.period_start <= t.txn_date <= st.period_end
                             for t in st.transactions)
                     and all(st.period_start <= d <= issued for d, _ in db[1:]))
    c["period_valid"] = period_ok
    st.post_cutoff_items = len(late)

    # 5. no unexplained amounts: replay the printed DAILY BALANCE series from the
    # transactions. Any transaction missed (or invented) breaks a printed balance.
    replay_ok = False
    if period_ok:
        dates = [d for d, _ in db]
        if opening_day:
            dates = dates[1:]
            db = [(None, db[0][1])] + db[1:]
        net = defaultdict(Decimal)
        for t in st.transactions:
            # post-cut-off month-end items are carried in the final printed balance
            net[min(t.txn_date, dates[-1]) if t.txn_date > st.statement_issued
                else t.txn_date] += t.signed_amount
        replay_ok = len(dates) == len(set(dates)) and \
            set(net) <= set(dates if opening_day else dates[1:])
        running = st.opening_balance
        for d, bal in db[1:]:
            running += net.get(d, Decimal("0"))
            if running != bal:
                replay_ok = False
        last_bal = db[-1][1]
        replay_ok = replay_ok and last_bal == st.closing_balance
    c["daily_balances_replay"] = replay_ok
    c["amounts_are_decimal"] = all(isinstance(t.amount, Decimal) for t in st.transactions) and \
        all(isinstance(v, Decimal) for v in (st.opening_balance, st.closing_balance,
                                             st.total_credits, st.total_debits)
            if v is not None)
    c["has_statement_date"] = st.period_end is not None


def summary(st: ParsedStatement) -> dict:
    """Safe-to-print summary: masked account, codes, counts. No descriptions."""
    return {
        "file": st.source_path, "sha256": st.file_sha256[:12], "status": st.status,
        "account": st.masked_account, "product": st.product,
        "period": [str(st.period_start) if st.period_start else None,
                   str(st.period_end) if st.period_end else None],
        "transactions": len(st.transactions),
        "failed_checks": sorted(k for k, v in st.checks.items() if not v),
        "issues": sorted({i.code for i in st.issues}),
    }
