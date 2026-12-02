"""Synthetic Frost-layout statement PDFs for the bank importer tests.

Every name, account number and amount here is INVENTED. The generator writes a
minimal PDF by hand (no third-party library) using the standard Courier font at
8 pt, i.e. 4.8 pt per character -- the same monospaced grid as the real
statements -- so the real parser runs unchanged against it.

``statement(**spec)`` returns the page rows; ``write(path, spec)`` renders them.
Tamper hooks in the spec (``drop``, ``override``, ``extra_rows`` ...) produce the
broken variants the validation tests need.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

D = Decimal
CW, LH, TOP, LEFT = 4.8, 10.0, 770.0, 10.0


def money(v: Decimal) -> str:
    s = f"{abs(v):,.2f}"
    s = s[1:] if s.startswith("0.") else s          # Frost prints '.00', '.45'
    return s + ("-" if v < 0 else "")


def balance(v: Decimal, od_space=False) -> str:
    return money(v) + ((" OD" if od_space else "OD") if v < 0 else "")


def _row(*cells):
    """cells: (col, text) -> one fixed-width line."""
    line = ""
    for col, text in cells:
        if len(line) < col:
            line += " " * (col - len(line))
        elif line:
            line += " "
        line += text
    return line


def _rule(title):
    return _row((2, "-" * 38), (44, title), (70, "-" * 36))


def statement(account="141234567", product="FROST BUSINESS CHECKING",
              entity="EXAMPLE FOODS LLC", dba=("DBA TEST KITCHEN LLC",),
              issued=dt.date(2026, 8, 31), prev=dt.date(2026, 7, 31), opening=D("1000.00"),
              deposits=(), teller=(), debits=(), checks=(), override=None, drop=(),
              extra_rows=None, pre_rows=None, rows_per_page=60, sort_code=False, blank_trailing_page=False,
              second_account=None, counts=None, image_caption=False, omit_page=None,
              date_marker=None):
    """Build the statement. Amount tuples: (date, Decimal, type, description)."""
    override = override or {}
    dep = list(deposits) + [(d, a, "TELLER DEPOSIT", "") for d, a in teller]
    deb = list(debits) + [(d, a, "CHECK", n) for d, n, a, _f in checks]
    total_cr = sum((a for _, a, _, _ in dep), D("0"))
    total_db = sum((a for _, a, _, _ in deb), D("0"))
    closing = opening + total_cr - total_db
    # daily balances (items dated after the cut-off fold into the last date)
    net = {}
    for d, a, _, _ in dep:
        net[min(d, issued)] = net.get(min(d, issued), D("0")) + a
    for d, a, _, _ in deb:
        net[min(d, issued)] = net.get(min(d, issued), D("0")) - a
    daily, run = [(prev, opening)], opening
    for d in sorted(net):
        run += net[d]
        daily.append((d, run))
    totals = dict(opening=opening, closing=closing, credits=total_cr, debits=total_db,
                  daily=daily)
    totals.update(override)
    n_cr, n_db = counts or (len(dep), len(deb))

    body = []                      # rows after the page header; ("PAGEBREAK",) allowed
    body.append(_row((2, "BALANCE LAST STATEMENT |"), (29, "NO. |"), (45, "AMOUNT |"),
                     (54, "NO. |"), (70, "AMOUNT |"), (80, "BALANCE THIS STATEMENT")))
    body.append(_row((2, f"{balance(totals['opening']):>22} |"), (27, f"{n_cr:>5} |"),
                     (35, f"{money(totals['credits']):>16} |"), (53, f"{n_db:>4} |"),
                     (59, f"{money(totals['debits']):>17} |"),
                     (80, f"{balance(totals['closing']):>18}")))
    body.append("")
    body.extend(pre_rows or [])

    def single(title, items, kind):
        if not items:
            return
        body.append(_rule(title))
        hdr = _row((1, "DATE"), (18, "AMOUNT"), (32, "TRANSACTION"), (59, "DESCRIPTION"))
        body.append(hdr)
        for i, (d, a, t, desc) in enumerate(items):
            if (kind, i) in drop:
                continue
            body.append(("TXN", hdr, _row((1, d.strftime("%m-%d")), (10, f"{money(a):>14}"),
                                          (32, t), (59, desc))))

    single("DEPOSITS/CREDITS", list(deposits), "dep")
    if teller:
        if not deposits:
            body.append(_rule("DEPOSITS/CREDITS"))
        hdr = _row((1, "DATE"), (11, "TRANSACTION"), (46, "AMOUNT"), (54, "|"),
                   (57, "DATE"), (67, "TRANSACTION"), (102, "AMOUNT"))
        body.append(hdr)
        for i in range(0, len(teller), 2):
            cells = [(1, teller[i][0].strftime("%m-%d")), (11, "TELLER DEPOSIT"),
                     (37, f"{money(teller[i][1]):>15}"), (54, "|")]
            if i + 1 < len(teller):
                cells += [(57, teller[i + 1][0].strftime("%m-%d")), (67, "TELLER DEPOSIT"),
                          (93, f"{money(teller[i + 1][1]):>15}")]
            body.append(("TXN", hdr, _row(*cells)))
    if checks:
        body.append(_rule("CHECKS PAID"))
        hdr = _row((1, "DATE"), (11, "CHECK"), (28, "AMOUNT |"), (39, "DATE"), (49, "CHECK"),
                   (66, "AMOUNT |"), (77, "DATE"), (87, "CHECK"), (104, "AMOUNT"))
        body.append(hdr)
        for i in range(0, len(checks), 3):
            cells = []
            for j, base in enumerate((1, 39, 77)):
                if i + j >= len(checks):
                    break
                d, n, a, flags = checks[i + j]
                cells += [(base, d.strftime("%m-%d")), (base + 10, f"{n} {flags}".strip()),
                          (base + 20, f"{money(a):>13}")]
                if j < 2:
                    cells.append((base + 35, "|"))
            body.append(("TXN", hdr, _row(*cells)))
        body.append(_row((1, "* A BREAK IN CHECK NUMBER SEQUENCE")))
    single("OTHER WITHDRAWALS/DEBITS", list(debits), "deb")
    if extra_rows:
        for r in extra_rows:
            body.append(r)
    body.append(_rule("DAILY BALANCE"))
    dhdr = _row((1, "DATE"), (14, "BALANCE"), (38, "|"), (40, "DATE"), (54, "BALANCE"),
                (76, "|"), (78, "DATE"), (92, "BALANCE"))
    body.append(dhdr)
    db = totals["daily"]
    per_col = (len(db) + 2) // 3
    for r in range(per_col):
        cells = []
        for c, base in enumerate((1, 40, 78)):
            k = c * per_col + r
            if k < len(db):
                cells += [(base, db[k][0].strftime("%m-%d")),
                          (base + 8, f"{balance(db[k][1], od_space=True):>14}")]
            if c < 2:
                cells.append((base + 37, "|"))
        body.append(("TXN", dhdr, _row(*cells)))

    # paginate: a section that crosses a page reprints only its column header
    pages, cur = [], []
    for item in body:
        if len(cur) >= rows_per_page:
            pages.append(cur)
            cur = []
            if isinstance(item, tuple) and item[0] == "TXN":
                cur.append(item[1])
        if isinstance(item, tuple):
            cur.append(item[2])
        else:
            cur.append(item)
    pages.append(cur)

    n_pages = len(pages) + (1 if image_caption else 0)
    out = []
    for i, rows in enumerate(pages, start=1):
        head = [_row((84, "FOR INFORMATION CALL")), _row((84, "713-388-7800 OR 1-800-513-7678")),
                _row((10, "P.O. Box 1315 Houston, Texas 77251 Member FDIC")),
                _row((95, "STATEMENT ISSUED")),
                _row((74, date_marker), (99, issued.strftime("%m-%d-%Y"))) if date_marker
                else _row((99, issued.strftime("%m-%d-%Y"))),
                _row((98, f"Page {i} of {n_pages}"))]
        if i == 1:
            head.append(_row((15, "001"), (21, entity)) if sort_code else _row((21, entity)))
            head.append(_row((3, ">>>")))
            for x in dba:
                head.append(_row((21, x)))
            head += [_row((21, "609 MAIN ST STE 175")),
                     _row((21, "HOUSTON TX 77002"), (100, "0")),
                     _row((62, "Want to make fewer trips to the bank?"))]
        else:
            head.append(_row((21, entity)))
        acct = second_account if (second_account and i == 2) else account
        cont = " (CONTINUED)" if i > 1 else ""
        head.append(_row((2, f"{product} : ACCOUNT NO. {acct[:2]} {acct[2:]}{cont}")))
        foot = ["", _row((1, "Please examine your bank statement upon receipt and report any "
                             "differences."))]
        out.append(head + rows + foot)
    if image_caption:
        out.append([_row((84, "FOR INFORMATION CALL")), _row((95, "STATEMENT ISSUED")),
                    _row((99, issued.strftime("%m-%d-%Y"))),
                    _row((98, f"Page {n_pages} of {n_pages}")), _row((21, entity)),
                    _row((19, "08/04/26"), (34, "# 0"), (57, "$35.84"))])
    if omit_page:
        out.pop(omit_page - 1)
    if blank_trailing_page:
        out.append([])
    return out


def write_pdf(path, pages, no_text=False):
    objs = []

    def add(b):
        objs.append(b)
        return len(objs)

    cat = add(None)
    pages_id = add(None)
    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>")
    kids = []
    for rows in pages:
        if no_text:
            stream = b"0.5 w 50 50 m 500 700 l S 60 60 400 600 re S"
        else:
            parts = [b"BT /F1 8 Tf"]
            for r, line in enumerate(rows):
                if not line.strip():
                    continue
                esc = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
                parts.append(f"1 0 0 1 {LEFT:.2f} {TOP - r * LH:.2f} Tm ({esc}) Tj"
                             .encode("latin-1"))
            parts.append(b"ET")
            stream = b"\n".join(parts)
        content = add(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        kids.append(add(f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 612 792] "
                        f"/Resources << /Font << /F1 {font} 0 R >> >> /Contents {content} 0 R >>"
                        .encode()))
    objs[cat - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode()
    objs[pages_id - 1] = (f"<< /Type /Pages /Count {len(kids)} /Kids ["
                          + " ".join(f"{k} 0 R" for k in kids) + "] >>").encode()
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, b in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + b + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for o in offsets:
        out += f"{o:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objs) + 1} /Root {cat} 0 R >>\nstartxref\n{xref}\n%%EOF\n"
            .encode())
    with open(path, "wb") as f:
        f.write(bytes(out))
    return path


def write(path, **spec):
    no_text = spec.pop("no_text", False)
    return write_pdf(path, statement(**spec), no_text=no_text)


# A small, realistic month used by several tests (all values invented).
def august(account="141234567", entity="EXAMPLE FOODS LLC", dba=("DBA TEST KITCHEN LLC",),
           opening=D("29460.81"), **kw):
    d = lambda m, day: dt.date(2026, m, day)  # noqa: E731
    spec = dict(
        account=account, entity=entity, dba=dba, opening=opening,
        issued=d(8, 31), prev=d(7, 31),
        deposits=[(d(8, 3), D("6919.00"), "ACCOUNT TRANSFER", "FROM ACCOUNT xxxxx9876"),
                  (d(8, 5), D("129.70"), "FROST CONNECT TRANSFER", "FROM ACCOUNT xxxxx9876"),
                  (d(8, 5), D("129.70"), "FROST CONNECT TRANSFER", "FROM ACCOUNT xxxxx9876"),
                  (d(8, 12), D("129.70"), "ELECTRONIC DEPOSIT", "CARD SETTLEMENT 000111222333"),
                  (d(8, 20), D("0.10"), "ELECTRONIC DEPOSIT", "MICRO DEPOSIT"),
                  (d(8, 20), D("0.20"), "ELECTRONIC DEPOSIT", "MICRO DEPOSIT")],
        debits=[(d(8, 4), D("6919.00"), "ELECTRONIC DEBIT", "TO-4400112233"),
                (d(8, 12), D("1420.00"), "ELECTRONIC DEBIT", "VENDOR PAY 778899001122"),
                (d(8, 13), D("35.00"), "OVERDRAFT FEE", ""),
                (d(8, 19), D("15.00"), "ANALYSIS CHARGE", "ACCOUNT ACTIVITY FOR PREVIOUS BILLING PERIOD"),
                (d(8, 29), D("0.00"), "ELECTRONIC DEBIT", "INSURER ACH DEBIT")],
    )
    spec.update(kw)
    return spec
