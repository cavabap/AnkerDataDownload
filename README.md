# Anker Solix console reader

This first version logs in to the Anker Solix cloud, reads the available site,
device, and energy information, and saves the API's returned data as JSON files.
The library is experimental and uses Anker's unofficial cloud API.

Use Windows Credential Manager for saved credentials. The program never writes
your credentials into the project or its JSON exports. Credentials are stored
under your Windows account outside the project, and Git cannot see or track
them. The program retrieves them locally when it runs; as with other Windows
Credential Manager entries, software running as your Windows account can use
that account's credentials.

## Setup on Windows

Python 3.13 is installed on this machine. Open PowerShell in this folder and run:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Run

```powershell
python .\anker_console.py
```

When `.venv` exists, the script automatically re-launches itself with the
project's Python environment, so it can also be started from VS Code or with
the system `python` command.

Store your Anker login once:

```powershell
python .\anker_console.py --store-credentials
```

The password prompt does not display what you type. Future normal runs read the
saved email, password, and country from Windows Credential Manager. To remove
them later, run:

```powershell
python .\anker_console.py --clear-credentials
```

Enter the email and password for the Anker account that owns the system. Enter
the two-letter country code associated with the Anker account (for example,
`AT` for Austria). Energy data is available only for supported devices and
systems exposed to that account by the cloud API.

The installed Anker library has a Windows timezone conversion bug while it
derives current schedule presets from raw schedule data. I applied a local
compatibility fix in `.venv` so those comparisons use time-of-day values
directly. Reinstalling the library will overwrite that fix.

Each successful run creates a timestamped folder under `exports` with
`account.json`, `sites.json`, and `devices.json`. The JSON files are UTF-8 and
formatted for readability. The exports folder is ignored by Git because it
contains private account data.

## Daily PV power curve and MPPT curve check

Run the PV curve exporter:

```powershell
python .\anker_pv_export.py
```

Enter inclusive start and end dates in `YYYY-MM-DD` format. You can also provide
them as `--start 2026-06-01 --end 2026-06-07`. For each date the program
requests the app-style whole-system PV curve and tries the same daily curve
request separately for PV1–PV4. It writes timestamped power points only to
`pv_power_curves.csv`; it does not export daily kWh summaries. The CSV marks
whole-system points as `system` and MPPT requests as `PV1`–`PV4` and retains
each raw curve point.

Each run also writes a focused request/response trace for the start date, the
whole-system curve, and PV1. The trace JSON includes the request method,
endpoint, JSON body, decoded API response, library-parsed result, and the point
at 10:00 (or the time provided with `--trace-time`). It excludes request
headers and credentials. Choose another date or MPPT with `--trace-date` and
`--trace-mppt`. Each query requests a whole day; the API returns the individual
samples in that response, so no request is made per sample.

Energy queries are spaced 7.5 seconds apart. A week of data takes about four and a half
minutes for the five daily curve requests per day. The system curve currently
returns 20-minute samples in watts. The MPPT-specific daily curve requests may
return no points; those outcomes are recorded in `curve_query_status.jsonl`.
If the API returns no MPPT curve, the current known interface exposes only
daily per-MPPT kWh values, not per-MPPT power samples. Multiple panels wired in
parallel to one MPPT would remain grouped together.

## PV statistics curve endpoint

The separate `anker_pv_statistics_export.py` program queries the app-related
`charging_pv_svc/statisticsPv` endpoint once per day. Run it with:

```powershell
python .\anker_pv_statistics_export.py
```

It creates `pv_statistics_curve.csv`, `pv_statistics_daily_totals.csv`, and
`statistics_pv_responses.jsonl` under a timestamped folder in `exports`. The
JSONL preserves each request body and full decoded response for comparison with
the app. `statistics_pv_http_trace.jsonl` additionally records the actual HTTP
URL, request body, status, headers with authentication values redacted, and
response body as received by aiohttp (after automatic decompression). Daily
requests use the documented empty `end` field. This endpoint
accepts a device serial number and does not include an MPPT selector, so its
curve may be device-level rather than per-MPPT.
