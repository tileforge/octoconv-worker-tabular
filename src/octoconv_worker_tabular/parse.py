"""Bounded, flat table interchange. This process never receives protocol credentials."""

import csv
import datetime as dt
import decimal
import json
import math
import re
import sys
import zipfile
from pathlib import Path

MAX_ROWS = 100_000
MAX_COLUMNS = 256
MAX_CELLS = 1_000_000
MAX_DECODED = 96 << 20
MAX_TEXT = 32_767
DELIMITERS = {"comma": ",", "semicolon": ";", "tab": "\t"}


def headers(names):
    names = list(names)
    if (
        not 1 <= len(names) <= MAX_COLUMNS
        or any(
            not isinstance(s, str) or not s.strip() or len(s) > MAX_TEXT or "\x00" in s
            for s in names
        )
        or len(set(names)) != len(names)
    ):
        raise ValueError("missing or duplicate column name")
    return names


def cell(value):
    if value is None or isinstance(value, (bool, dt.date, dt.time)):
        return value
    if isinstance(value, int):
        if -(2**63) <= value < 2**63:
            return value
        raise ValueError("integer outside signed 64-bit range")
    if isinstance(value, float) and math.isfinite(value):
        return value
    if isinstance(value, decimal.Decimal):
        if (
            value.is_finite()
            and abs(value.adjusted()) < 1000
            and abs(value.as_tuple().exponent) <= 1000
        ):
            return value
        raise ValueError("unsupported decimal")
    if isinstance(value, str) and len(value) <= MAX_TEXT and "\0" not in value:
        return value
    raise ValueError("expected a finite scalar")


def collect(names, records):
    names = headers(names)
    rows = []
    size = 0
    for row in records:
        if len(row) != len(names):
            raise ValueError("row has wrong number of cells")
        if len(rows) >= MAX_ROWS or (len(rows) + 1) * len(names) > MAX_CELLS:
            raise ValueError("table too large")
        values = [cell(x) for x in row]
        size += sum(len(x.encode("utf-8")) for x in values if isinstance(x, str))
        if size > MAX_DECODED:
            raise ValueError("decoded text too large")
        rows.append(values)
    if not rows:
        raise ValueError("no data rows")
    return names, rows


def read_csv(path, opts):
    csv.field_size_limit(MAX_TEXT)
    with path.open(encoding="utf-8-sig", newline="") as stream:
        delimiter = DELIMITERS.get(opts.get("delimiter"))
        if not delimiter:
            sample = stream.read(16384)
            stream.seek(0)
            try:
                delimiter = csv.Sniffer().sniff(sample, delimiters=",;\t").delimiter
            except csv.Error:
                delimiter = ","
        reader = csv.reader(stream, delimiter=delimiter, strict=True)
        names, rows = collect(next(reader), (r for r in reader if r))
    # Infer a column only when every populated value agrees. An identifier
    # with leading zeroes or >15 significant digits stays text in every row.
    for i in range(len(names)):
        values = [r[i] for r in rows if r[i] != ""]
        convert = None
        if values and all(v.lower() in ("true", "false") for v in values):
            convert = lambda v: v.lower() == "true"
        elif values and all(
            re.fullmatch(r"-?(0|[1-9]\d{0,14})", v, re.ASCII) for v in values
        ):
            convert = int
        elif values and all(
            re.fullmatch(r"-?(0|[1-9]\d*)(\.\d+)?", v, re.ASCII)
            and len(v.lstrip("-").replace(".", "")) <= 15
            for v in values
        ):
            convert = decimal.Decimal
        for row in rows:
            if row[i] == "":
                row[i] = None
            elif convert:
                row[i] = convert(row[i])
    return names, rows


def object_pairs(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def read_json(path):
    content = json.loads(
        path.read_text(encoding="utf-8-sig"),
        object_pairs_hook=object_pairs,
        parse_float=decimal.Decimal,
    )
    if not isinstance(content, list) or not content or len(content) > MAX_ROWS:
        raise ValueError("expected array")
    columns = {}
    for item in content:
        if not isinstance(item, dict):
            raise TypeError("expected objects")
        columns.update(dict.fromkeys(item))
        if len(columns) > MAX_COLUMNS:
            raise ValueError("too many columns")
    return collect(columns, ([item.get(k) for k in columns] for item in content))


def excel_value(c):
    if c.data_type in ("f", "e"):
        raise ValueError("replace formulas and errors with values")
    x = c.value
    if (
        isinstance(x, (int, float))
        and not isinstance(x, bool)
        and x >= 0
        and int(x) == x
    ):
        mask = (c.number_format or "").split(";", 1)[0]
        if re.fullmatch("0{2,128}", mask):
            return str(int(x)).zfill(len(mask))
    return x


def read_xlsx(path, opts):
    import openpyxl
    from openpyxl.xml import DEFUSEDXML

    if not DEFUSEDXML:
        raise RuntimeError("hardened XML reader required")
    with zipfile.ZipFile(path) as z:
        members = z.infolist()
        if len(members) > 4096 or sum(x.file_size for x in members) > MAX_DECODED:
            raise ValueError("workbook too large")
        if any(
            x.flag_bits & 1 or x.filename.lower().endswith("vbaproject.bin")
            for x in members
        ):
            raise ValueError("unsupported workbook")
    with path.open("rb") as stream:
        book = openpyxl.load_workbook(
            stream, read_only=True, data_only=False, keep_links=False
        )
        try:
            ws = book[opts["sheet"]] if "sheet" in opts else book.worksheets[0]
            # Some producers emit an incorrect dimension tag.
            ws.reset_dimensions()
            records = ws.iter_rows()
            first = [excel_value(c) for c in next(records)]
            while first and first[-1] is None:
                first.pop()
            names = headers(first)

            def values():
                pending = 0
                for i, row in enumerate(records, 1):
                    # A distant formatted cell must not determine table width.
                    # Still bound how many worksheet rows can be visited.
                    if i > MAX_ROWS:
                        raise ValueError("sheet too large")
                    if any(c.value is not None for c in row[len(names) :]):
                        raise ValueError("missing header")
                    values = [excel_value(c) for c in row[: len(names)]]
                    if all(v is None for v in values):
                        pending += 1
                        continue
                    for _ in range(pending):
                        yield [None] * len(names)
                    pending = 0
                    yield values + [None] * max(0, len(names) - len(values))

            return collect(names, values())
        finally:
            book.close()


def read_parquet(path):
    import pyarrow.parquet as pq

    with pq.ParquetFile(
        path, thrift_string_size_limit=4 << 20, thrift_container_size_limit=200000
    ) as f:
        meta = f.metadata
        if (
            not 0 < meta.num_rows <= MAX_ROWS
            or not 0 < meta.num_columns <= MAX_COLUMNS
            or meta.num_rows * meta.num_columns > MAX_CELLS
            or meta.num_row_groups > 4096
        ):
            raise ValueError("unsupported table size")
        size = 0
        for i in range(meta.num_row_groups):
            group = meta.row_group(i)
            size += group.total_byte_size
            if (
                group.total_byte_size < 0
                or size > MAX_DECODED
                or any(group.column(k).file_path for k in range(group.num_columns))
            ):
                raise ValueError("external or oversized column")
        names = headers(f.schema_arrow.names)

        def records():
            for batch in f.iter_batches(batch_size=1024, use_threads=False):
                if batch.nbytes > MAX_DECODED:
                    raise ValueError("batch too large")
                yield from zip(*(column.to_pylist() for column in batch.columns))

        return collect(names, records())


def plain(value):
    if isinstance(value, (dt.date, dt.time)):
        return value.isoformat()
    return value


def csv_value(v):
    v = plain(v)
    if isinstance(v, str) and (
        v.lstrip().startswith(("=", "+", "-", "@")) or v.startswith(("\r", "\n", "\t"))
    ):
        return "'" + v
    return v


def write_xlsx(path, names, rows):
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell

    book = Workbook(write_only=True, iso_dates=True)
    ws = book.create_sheet("Data")

    def excel(v):
        if (
            isinstance(v, (float, decimal.Decimal, int))
            and not isinstance(v, bool)
            and (
                len(decimal.Decimal(str(v)).as_tuple().digits) > 15
                or abs(v) >= 10**15
                or 0 < abs(v) < 1e-307
            )
        ):
            v = str(v)
        if isinstance(v, (dt.datetime, dt.time)) and (v.tzinfo or v.microsecond % 1000):
            v = v.isoformat()
        if isinstance(v, str):
            if len(v.encode("utf-16-le")) > 2 * MAX_TEXT:
                raise ValueError("text too long for Excel")
            c = WriteOnlyCell(ws, value=v)
            c.data_type = "s"
            return c
        return v

    ws.append([excel(n) for n in names])
    for row in rows:
        ws.append([excel(v) for v in row])
    book.save(path)


def write_parquet(path, names, rows):
    import pyarrow as pa
    import pyarrow.parquet as pq

    columns = []
    for values in zip(*rows):
        kinds = {type(v) for v in values if v is not None}
        if len(kinds) > 1 and kinds <= {int, float, decimal.Decimal}:
            values = [None if v is None else decimal.Decimal(str(v)) for v in values]
        elif len(kinds) > 1:
            raise ValueError("incompatible column types")
        columns.append(pa.array(values))
    pq.write_table(pa.Table.from_arrays(columns, names=names), path, compression="zstd")


def encode_json(v):
    if isinstance(v, decimal.Decimal):
        return str(v)
    return json.dumps(plain(v), ensure_ascii=False, allow_nan=False)


def transform(path, out, source, target, opts):
    if source == "csv":
        names, rows = read_csv(path, opts)
    elif source == "xlsx":
        names, rows = read_xlsx(path, opts)
    elif source == "json":
        names, rows = read_json(path)
    elif source == "parquet":
        names, rows = read_parquet(path)
    else:
        raise ValueError("source")
    if target == "csv":
        with out.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(
                stream, delimiter=DELIMITERS[opts.get("delimiter", "comma")]
            )
            writer.writerow([csv_value(n) for n in names])
            for row in rows:
                writer.writerow([csv_value(v) for v in row])
    elif target == "json":
        keys = [encode_json(n) for n in names]
        with out.open("w", encoding="utf-8") as stream:
            stream.write("[")
            for i, row in enumerate(rows):
                if i:
                    stream.write(",")
                stream.write(
                    "{"
                    + ",".join(k + ":" + encode_json(v) for k, v in zip(keys, row))
                    + "}"
                )
            stream.write("]\n")
    elif target == "xlsx":
        write_xlsx(out, names, rows)
    elif target == "parquet":
        write_parquet(out, names, rows)
    else:
        raise ValueError("target")


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from isolate import confine

    try:
        confine()
    except (OSError, RuntimeError):
        return 72
    limit = int(sys.argv[1])
    source, target, opts = json.loads(Path("options").read_text())
    result = Path("result")
    transform(Path("source"), result, source, target, opts)
    return 0 if 0 < result.stat().st_size <= limit else 73


if __name__ == "__main__":
    sys.exit(main())
