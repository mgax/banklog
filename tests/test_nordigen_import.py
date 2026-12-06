import gzip
import json

from banklog.ledger import Ledger, normalize
from banklog.nordigen_import import import_dump, read_tables, unescape


def tx(date, amount, tid=None, internal=None, text="coffee", **extra):
    out = {
        "bookingDate": date,
        "transactionAmount": {"amount": amount, "currency": "RON"},
        "remittanceInformationUnstructured": text,
        **extra,
    }
    if tid:
        out["transactionId"] = tid
    if internal:
        out["internalTransactionId"] = internal
    return out


def copy_field(value):
    return value.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n")


def write_dump(path, accounts, transactions):
    """accounts: [(id, institution, api_details)]; transactions: [(account id, created_at, api_data)]."""
    lines = [
        "SET statement_timeout = 0;",
        "COPY public.django_nordigen_institution (id, created_at, updated_at, nordigen_id, api_data) FROM stdin;",
    ]
    institutions = sorted({institution for _, institution, _ in accounts})
    for n, institution in enumerate(institutions):
        lines.append(f"{n}\t2022-01-01\t2022-01-01\t{institution}\t{{}}")
    lines += [
        "\\.",
        "COPY public.django_nordigen_account (id, nordigen_id, api_details, institution_id, alias) FROM stdin;",
    ]
    for account_id, institution, details in accounts:
        details_json = copy_field(json.dumps({"account": details}))
        lines.append(f"{account_id}\tng-{account_id}\t{details_json}\t{institutions.index(institution)}\t\\N")
    lines += [
        "\\.",
        "COPY public.django_nordigen_transaction (id, created_at, account_id, api_data) FROM stdin;",
    ]
    for n, (account_id, created, data) in enumerate(transactions):
        lines.append(f"{n}\t{created}\t{account_id}\t{copy_field(json.dumps(data))}")
    lines.append("\\.")
    with gzip.open(path, "wt") as f:
        f.write("\n".join(lines) + "\n")


def read(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_unescape_copy_fields():
    assert unescape(r"\N") is None
    assert unescape(r"a\tb\\c\nd") == "a\tb\\c\nd"


def test_read_tables_ignores_other_tables():
    lines = [
        "COPY public.other (id) FROM stdin;",
        "1",
        "\\.",
        "COPY public.wanted (id, x) FROM stdin;",
        "1\ta\\tb",
        "\\.",
    ]
    assert read_tables(lines, {"wanted"}) == {"wanted": [{"id": "1", "x": "a\tb"}]}


LIBRA = {"iban": "RO04BREL", "currency": "RON"}


def test_imports_rows_before_cutoff_and_keeps_libra_shared_ids(tmp_path):
    ledger = Ledger(tmp_path / "ledger")
    ledger.add("libra", "RO04BREL-RON", [normalize(tx("2025-02-05", "-1", "t3"), "gocardless")])
    dump = tmp_path / "db.sql.gz"
    write_dump(
        dump,
        [(9, "LIBRA_BRELROBU", LIBRA)],
        [
            (9, "2024-01-01", tx("2024-01-01", "-10", "t1", "a")),
            (9, "2024-01-01", tx("2024-01-01", "-0.5", "t1", "b", text="fee")),
            (9, "2025-02-05", tx("2025-02-05", "-1", "t3", "c", entryReference="changed")),
        ],
    )
    [account] = import_dump(dump, ledger, echo=lambda line: None)
    assert (account.added, account.before_cutoff, account.missing) == (2, 2, 0)
    rows = read(tmp_path / "ledger/libra/RO04BREL-RON/2024.jsonl")
    assert sorted(r["amount"] for r in rows) == ["-0.5", "-10"]
    assert {r["source"] for r in rows} == {"nordigen"}
    # The ledger's own row for the cutoff day wins over the old one.
    assert read(tmp_path / "ledger/libra/RO04BREL-RON/2025.jsonl")[0]["source"] == "gocardless"

    [again] = import_dump(dump, ledger, echo=lambda line: None)
    assert again.added == 0


def test_wise_keeps_last_stored_copy_and_rows_missing_from_ledger(tmp_path):
    ledger = Ledger(tmp_path / "ledger")
    ledger.add(
        "wise",
        "RO22-RON",
        [
            normalize(tx("2024-11-22", "250", "45711135.CARD-1"), "gocardless"),
            normalize(tx("2025-03-10", "-7", "45711135.CARD-2"), "gocardless"),
        ],
    )
    dump = tmp_path / "db.sql.gz"
    write_dump(
        dump,
        [(12, "WISE_TRWIGB22", {"iban": "RO22", "currency": "RON"}), (99, "SANDBOXFINANCE_SFIN0000", {"iban": "GL"})],
        [
            (12, "2023-09-10", tx("2023-09-09", "-5000.00", "w1", "x1")),
            (12, "2023-09-16", tx("2023-09-09", "-5002.67", "w1", "x2")),
            (12, "2023-09-17", tx("2023-09-09", "-5002.67", "w1", "x3")),
            # Old id format for a row the ledger has under a new id: matched on date and amount.
            (12, "2024-11-23", tx("2024-11-22", "250", "45711135.TU9OR", "x4")),
            # A refunded card payment, gone from the ledger: both rows imported although they share an id.
            (
                12,
                "2025-03-05",
                tx("2025-03-04", "-41.20", "45711135.CARD-9", "x5", bookingDateTime="2025-03-04T08:16Z"),
            ),
            (12, "2025-03-06", tx("2025-03-05", "41.20", "45711135.CARD-9", "x6", bookingDateTime="2025-03-05T04:26Z")),
            (99, "2022-01-01", tx("2022-01-01", "1", "s1")),
        ],
    )
    lines = []
    [account] = import_dump(dump, ledger, echo=lines.append)
    assert lines[0].startswith("skipped SANDBOXFINANCE_SFIN0000/GL")
    assert (account.added, account.before_cutoff, account.missing, account.copies) == (3, 1, 2, 2)
    [old] = read(tmp_path / "ledger/wise/RO22-RON/2023.jsonl")
    assert old["amount"] == "-5002.67"
    assert [r["amount"] for r in read(tmp_path / "ledger/wise/RO22-RON/2025.jsonl")] == ["-41.20", "41.20", "-7"]
