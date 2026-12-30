import csv
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq

from octoconv_worker_tabular.convert import valid_options
from octoconv_worker_tabular.parse import transform


class Tables(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.rows = [
            {"Код": "00123", "Штук": 23, "Цена": 13.5, "В наличии": True},
            {"Код": "00004", "Штук": 45, "Цена": 19.75, "В наличии": False},
        ]
        (self.root / "a.json").write_text(json.dumps(self.rows))
        (self.root / "a.csv").write_text(
            "\ufeffКод;Штук;Цена;В наличии\n00123;23;13.5;true\n00004;45;19.75;false\n"
        )
        book = openpyxl.Workbook()
        book.active.append(["Description"])
        sheet = book.create_sheet("Детали")
        sheet.append(list(self.rows[0]))
        for i, r in enumerate(self.rows):
            sheet.append([int(r["Код"]), *list(r.values())[1:]])
            sheet.cell(i + 2, 1).number_format = "00000"
        book.save(self.root / "a.xlsx")
        pq.write_table(pa.Table.from_pylist(self.rows), self.root / "a.parquet")

    def test_all_pairs(self):
        for source in ("csv", "xlsx", "json", "parquet"):
            for target in ("csv", "xlsx", "json", "parquet"):
                if source == target:
                    continue
                with self.subTest(source=source, target=target):
                    out = self.root / ("out." + target)
                    opts = {"sheet": "Детали"} if source == "xlsx" else {}
                    transform(self.root / ("a." + source), out, source, target, opts)
                    if target == "json":
                        self.assertEqual(json.loads(out.read_bytes()), self.rows)
                    elif target == "xlsx":
                        sheet = openpyxl.load_workbook(out).active
                        self.assertEqual(
                            list(sheet.values)[1], tuple(self.rows[0].values())
                        )
                        self.assertIsInstance(sheet["D2"].value, bool)
                    elif target == "parquet":
                        table = pq.read_table(out)
                        self.assertEqual(
                            table.column(0).to_pylist(), ["00123", "00004"]
                        )
                        self.assertTrue(pa.types.is_integer(table.column(1).type))
                        self.assertTrue(pa.types.is_boolean(table.column(3).type))
                    else:
                        with out.open(encoding="utf8", newline="") as f:
                            self.assertEqual(next(csv.DictReader(f))["Код"], "00123")

    def test_formula_like_strings_stay_literal(self):
        src = self.root / "a.json"
        src.write_text('[{"a":"=1+1","b":"@name","c":-5}]')
        out = self.root / "out.xlsx"
        transform(src, out, "json", "xlsx", {})
        self.assertEqual(openpyxl.load_workbook(out).active["A2"].data_type, "s")
        out = self.root / "out.csv"
        transform(src, out, "json", "csv", {"delimiter": "semicolon"})
        self.assertIn("'=1+1;'@name;-5", out.read_text())

    def test_quoted_csv_and_long_identifiers(self):
        src = self.root / "a.csv"
        src.write_text('id,field,blank\n1234567890123456,"two,\nlines",\n')
        out = self.root / "a.json"
        transform(src, out, "csv", "json", {"delimiter": "comma"})
        self.assertEqual(
            json.loads(out.read_bytes()),
            [{"id": "1234567890123456", "field": "two,\nlines", "blank": None}],
        )

    def test_styled_trailing_cells(self):
        src = self.root / "a.xlsx"
        out = self.root / "out.json"
        book = openpyxl.Workbook()
        sheet = book.active
        sheet.append(["SKU"])
        sheet.append(["00123"])
        sheet["B2"].number_format = "00000"
        book.save(src)
        transform(src, out, "xlsx", "json", {})
        self.assertEqual(json.loads(out.read_bytes()), [{"SKU": "00123"}])
        sheet["B2"] = 45
        book.save(src)
        with self.assertRaises(ValueError):
            transform(src, out, "xlsx", "json", {})

    def test_bad_input(self):
        for data in (
            '[{"x":1,"x":2}]',
            "[]",
            '[{"n":null,"s":[1]}]',
            '[{"n":NaN}]',
            '[{"n":{}}]',
        ):
            with self.subTest(data=data), self.assertRaises((ValueError, TypeError)):
                src = self.root / "a.json"
                src.write_text(data)
                transform(src, self.root / "out", "json", "csv", {})
        for data in ("x,x\n1,2\n", "x,y\n1,2,3\n"):
            with self.subTest(data=data), self.assertRaises(ValueError):
                src = self.root / "a.csv"
                src.write_text(data)
                transform(src, self.root / "out", "csv", "json", {})
        self.assertFalse(valid_options("json", "xlsx", {"sheet": "A"}))
        self.assertFalse(valid_options("xlsx", "json", {"delimiter": "comma"}))
        self.assertFalse(valid_options("csv", "json", {"delimiter": "pipe"}))
        self.assertFalse(valid_options("csv", "json", {"bad": True}))
        with self.assertRaises(KeyError):
            transform(
                self.root / "a.xlsx",
                self.root / "out",
                "xlsx",
                "json",
                {"sheet": "missing"},
            )

    def test_stale_dimensions_and_trailing_styles(self):
        import zipfile

        book = openpyxl.Workbook()
        sh = book.active
        sh.append(["id"])
        sh.append(["00123"])
        sh["A4"] = "00024"
        sh["B6"].number_format = "00000"
        sh["KZ4"].number_format = "00000"
        source = self.root / "styled.xlsx"
        book.save(source)
        xlsx = self.root / "a.xlsx"
        with zipfile.ZipFile(source) as z, zipfile.ZipFile(xlsx, "w") as edited:
            for name in z.namelist():
                body = z.read(name)
                if name.endswith("sheet1.xml"):
                    body = body.replace(b"A1:KZ6", b"A1:XFD1048576")
                edited.writestr(name, body)
        out = self.root / "styled.json"
        transform(xlsx, out, "xlsx", "json", {})
        self.assertEqual(
            json.loads(out.read_bytes()),
            [{"id": "00123"}, {"id": None}, {"id": "00024"}],
        )

    def test_submillisecond_timestamps_survive_excel(self):
        from datetime import datetime, time

        value = datetime(2025, 1, 2, 3, 4, 5, 123456)
        tm = time(3, 4, 5, 234567)
        src = self.root / "a.parquet"
        pq.write_table(pa.table({"timestamp": [value], "time": [tm]}), src)
        out = self.root / "times.xlsx"
        transform(src, out, "parquet", "xlsx", {})
        sheet = openpyxl.load_workbook(out).active
        self.assertEqual(sheet["A2"].value, value.isoformat())
        self.assertEqual(sheet["B2"].value, tm.isoformat())
