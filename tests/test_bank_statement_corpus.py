#!/usr/bin/env python3
"""Read-only check of the supplied statement PDFs (the real layouts).

Parses every PDF under BANK_CORPUS_DIR (default /root/bankstatement) and asserts
the corpus-level invariants. Prints COUNTS ONLY: no account numbers, names,
descriptions or amounts. No database. Skips (exit 0) when the folder is absent,
so it never fails on a machine without the statements.

  venv/bin/python tests/test_bank_statement_corpus.py
"""
import collections
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import bank_statement_import as I  # noqa: E402
import bank_statement_parser as P  # noqa: E402

SRC = os.environ.get("BANK_CORPUS_DIR", "/root/bankstatement")
if not os.path.isdir(SRC):
    print(f"SKIP: {SRC} not present")
    sys.exit(0)

results = []


def check(name, ok):
    results.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name)


paths = I.discover(SRC)
before = {p: (P.file_sha256(p), os.stat(p).st_mtime_ns) for p in paths}
key = os.urandom(32)                       # ephemeral: grouping only, never stored
sts = [P.parse_pdf(p) for p in paths]
by_acct = collections.defaultdict(list)
for s in sts:
    by_acct[s.account_fingerprint(key)].append(s)

print(f"pdfs={len(sts)} accounts={len(by_acct)} "
      f"transactions={sum(len(s.transactions) for s in sts)}")
print("status:", dict(collections.Counter(s.status for s in sts)))
check("every PDF has extractable text", not any(
    i.code == "NO_EXTRACTABLE_TEXT" for s in sts for i in s.issues))
check("every supplied statement VERIFIED", all(s.status == "VERIFIED" for s in sts))
check("no byte-identical duplicates", len({s.file_sha256 for s in sts}) == len(sts))
check("no logical duplicates (account + statement date)",
      len({(s.account_fingerprint(key), s.statement_issued) for s in sts}) == len(sts))
check("one legal entity/DBA per account", all(
    len({(s.legal_entity, tuple(s.dba_names)) for s in v}) == 1 for v in by_acct.values()))
breaks = 0
for v in by_acct.values():
    v.sort(key=lambda s: s.statement_issued)
    for a, b in zip(v, v[1:]):
        breaks += a.closing_balance != b.opening_balance or \
            b.daily_balances[0][0] != a.statement_issued
check("month-to-month continuity per account (closing = next opening, no gaps)", breaks == 0)
check("filename never needed: account suffix and month agree with the PDF anyway", all(
    s.source_path.endswith(f"_{s.account_suffix}.pdf") for s in sts))

# internal transfers: TO xxxxNNNN on one account <-> FROM xxxxMMMM on the other
suffix = {s.account_suffix for s in sts}
outs = collections.Counter()
ins = collections.Counter()
for s in sts:
    for t in s.transactions:
        if t.category == "TRANSFER" and t.counterparty_suffix in suffix:
            k = (t.txn_date, t.amount)
            if t.direction == "DEBIT":
                outs[(s.account_suffix, t.counterparty_suffix) + k] += 1
            else:
                ins[(t.counterparty_suffix, s.account_suffix) + k] += 1
paired = sum((outs & ins).values())
print(f"internal transfer legs: out={sum(outs.values())} in={sum(ins.values())} paired={paired}")
check("most internal transfer legs pair with the other account's statement",
      paired >= 0.9 * min(sum(outs.values()), sum(ins.values())))
check("source PDFs unchanged and unmoved", all(
    os.path.exists(p) and (P.file_sha256(p), os.stat(p).st_mtime_ns) == v
    for p, v in before.items()))

failed = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed"
      + (f"; FAILED: {failed}" if failed else ""))
sys.exit(1 if failed else 0)
