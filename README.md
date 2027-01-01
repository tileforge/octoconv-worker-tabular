# 🐙 OctoConv Tabular Worker

<a name="octoconv-tabular"></a>Convert a single table between CSV, XLSX, JSON and Parquet. Turn a parts
list into JSON or export a named worksheet to a compressed Parquet file.

<p align="center">
  <picture>
    <source media="(max-width: 600px)" srcset="assets/readme/hero-mobile.svg">
    <img src="assets/readme/hero.svg" width="100%"
         alt="Two CSV rows become JSON objects with numeric quantities for three bolts and six nuts.">
  </picture>
</p>

[Quick start](#quick-start) · [Formats](#formats-and-options) · [Limits](#limits-and-isolation) ·
[Worker setup](#use-with-standalone) · [Manifest](schema/manifest-tabular.json)

## Quick start

### Use with Standalone

**Run the worker** on a Linux host or VM with Landlock ABI 3 or newer and seccomp.
From the root of a fresh [OctoConv Standalone](https://github.com/tileforge/octoconv/blob/main/deploy/standalone/README.md) checkout, run

```sh
./octoconv install --profiles tabular
```

**Existing installation.** Changing profiles can restart Core. During a
maintenance window, stop new submissions, [pause active roles](https://github.com/tileforge/octoconv/blob/main/deploy/standalone/README.md#pause-for-maintenance)
and wait for running jobs to finish. Add `tabular` to `COMPOSE_PROFILES`
in `deploy/standalone/.env`, keeping the profiles already enabled.
From `deploy/standalone`, run `(unset COMPOSE_PROFILES && docker compose up -d --build)`
so the shell does not override the saved list. Check worker sessions
and resume only the roles you paused.

The worker runs locally over [Worker Protocol v2](https://github.com/tileforge/octoconv/blob/main/docs/WORKER-PROTOCOL.md) and shares the document quota.
Check `operations.tabular.document.pairs` in `GET /v1/formats`.

**Convert CSV to JSON.** Start in an empty directory.
Use Bash, curl 7.76+ and a [client key](https://github.com/tileforge/octoconv/blob/main/deploy/standalone/README.md#client-access).

```bash
printf 'part,qty\nBolt,3\nNut,6\n' > parts.csv
# Use a trusted host. Before entering a key, check that Core owns the
# loopback port with docker compose ps core in deploy/standalone.
# Set API_PORT to the published port if it differs from 8090.
API="http://127.0.0.1:${API_PORT:-8090}"
read -rs -p 'OctoConv API key ' OCTOCONV_API_KEY
printf 'Authorization: ApiKey %s\n' "$OCTOCONV_API_KEY" |
  curl -q --noproxy 127.0.0.1 -sS --fail-with-body "$API/v1/jobs" -H @- \
  -F operation=tabular -F target=json -F file=@parts.csv
```

Enter the `job_id` from the response to [check the job](https://github.com/tileforge/octoconv/blob/main/docs/API.md#table-conversion).

```bash
read -r -p 'Job ID ' JOB_ID
printf 'Authorization: ApiKey %s\n' "$OCTOCONV_API_KEY" |
  curl -q --noproxy 127.0.0.1 -sS --fail-with-body "$API/v1/jobs/$JOB_ID" -H @-
```

Repeat the status request while the job is `queued` or `active`. If it
fails, check `error_code`. When it is `done`, open `download_url` with the
[installation CA](https://github.com/tileforge/octoconv/blob/main/deploy/standalone/README.md#client-access).
Keep the signed link private and send the API key only to Core.

**Expected result** — The two quantities are numbers in the JSON array.

```json
[{"part":"Bolt","qty":3},{"part":"Nut","qty":6}]
```

## Formats and options

Choose any of the other three formats as the target. To export the `Orders`
worksheet in `orders.xlsx` as Parquet, reuse the API address and key from
[Quick start](#quick-start). Supply an exact worksheet name of 1–31 characters.

```bash
printf 'Authorization: ApiKey %s\n' "$OCTOCONV_API_KEY" |
  curl -q --noproxy 127.0.0.1 -sS --fail-with-body "$API/v1/jobs" -H @- \
  -F operation=tabular -F target=parquet -F file=@orders.xlsx \
  -F 'opts={"sheet":"Orders"}'
```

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
up to 100,000 data rows, 256 columns and 1,000,000 data cells. Text values are
limited to 32,767 characters each. Oversized workbooks, invalid headers
and unsupported values fail the job.

The parser runs as a separate Linux process with a private temporary
directory, Landlock, seccomp, resource limits and no protocol credentials.
The client reuses the OctoConv DocParse worker's protocol and isolation code.

## Development

Run `mise run test` for the format and protocol suite, `mise run lint` for Ruff,
and `mise run build` to build the Linux container.

## License

This repository does not specify a project license.
