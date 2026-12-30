# OctoConv Tabular

Convert one table between CSV, XLSX, JSON and Parquet over Worker Protocol v2.
The worker runs locally and uses the document quota in OctoConv Core.

## Use with Standalone

Enable the optional `tabular` profile and check `operations.tabular.document.pairs`
in `GET /v1/formats`. Choose a different output format from the input.

```sh
curl -H "Authorization: ApiKey $OCTOCONV_API_KEY" \
  -F operation=tabular -F target=parquet -F file=@orders.xlsx \
  -F 'opts={"sheet":"Orders"}' "$OCTOCONV_URL/v1/jobs"
```

Use the returned job ID with `GET /v1/jobs/{id}` and download its result.
The original upload follows the installation's normal retention policy.

| Format | Input and output rules |
|---|---|
| CSV | UTF-8 with optional input BOM. Comma, semicolon and tab are detected on import. Export defaults to comma. `opts.delimiter` accepts `comma`, `semicolon` or `tab`. |
| XLSX | First worksheet by default, or select an exact name using `opts.sheet`. Header row required. Output contains one sheet named Data. Formula and error cells are rejected. Export literal values before converting. |
| JSON | A nonempty array of flat objects. Missing fields become null. Duplicate keys, nested objects and arrays are rejected. |
| Parquet | One file of scalar columns, read with PyArrow. External column files are rejected. Output uses Zstandard compression. |

Headers must be unique, nonempty strings. CSV types are inferred per column.
Leading zeroes and identifiers longer than 15 digits stay text. Excel numeric
codes with simple zero masks such as `00000` become padded strings. CSV blanks
become null. Dates use ISO strings outside typed formats. Mixed incompatible
types cannot share a Parquet column. No formulas are executed. Spreadsheet
formula prefixes in CSV text are escaped with an apostrophe.

## Limits and isolation

Each attempt accepts up to 16 MiB and returns up to 32 MiB. Tables may have
up to 100,000 data rows, 256 columns and 1,000,000 data cells. Oversized
workbooks, invalid headers and unsupported values fail the job.
The parser runs as a separate Linux process with a private temporary
directory, Landlock, seccomp, resource limits and no protocol credentials.
The client reuses the OctoConv DocParse worker's protocol and isolation code.

## Development

Run `mise run test` for the format and protocol suite, `mise run lint` for Ruff,
and `mise run build` to build the Linux container.
