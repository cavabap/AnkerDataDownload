"""Export the Anker charging_pv_svc/statisticsPv curve to CSV and JSON."""

import argparse
import asyncio
import csv
import getpass
import json
import logging
import subprocess
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any


PROJECT_PYTHON = Path(__file__).resolve().parent / ".venv" / "Scripts" / "python.exe"
if sys.prefix == sys.base_prefix and PROJECT_PYTHON.is_file():
    raise SystemExit(subprocess.call([str(PROJECT_PYTHON), __file__, *sys.argv[1:]]))

from aiohttp import ClientSession, TraceConfig
from anker_solix_api import api
import keyring
from keyring.backends.Windows import WinVaultKeyring


LOGGER = logging.getLogger("anker_pv_statistics_export")
KEYRING_SERVICE = "AnkerDownload.AnkerSolix"
REQUEST_DELAY_SECONDS = 7.5
ENDPOINT = "charging_pv_svc/statisticsPv"


def credentials() -> tuple[str, str, str]:
    if sys.platform != "win32":
        raise RuntimeError("Credential storage is configured for Windows only.")
    keyring.set_keyring(WinVaultKeyring())
    email = keyring.get_password(KEYRING_SERVICE, "email")
    password = keyring.get_password(KEYRING_SERVICE, "password")
    country = keyring.get_password(KEYRING_SERVICE, "country") or "AT"
    if not email or not password:
        print("No saved Anker credentials found; enter them for this run.")
        email = input("Anker account email: ").strip()
        password = getpass.getpass("Anker account password: ")
        country = input("Country code (for example AT) [AT]: ").strip().upper() or "AT"
    return email, password, country


def ask_date(prompt: str) -> date:
    while True:
        try:
            return datetime.strptime(input(prompt).strip(), "%Y-%m-%d").date()
        except ValueError:
            print("Enter a date in YYYY-MM-DD format, for example 2026-06-30.")


def choose_solarbank(client: api.AnkerSolixApi) -> tuple[str, str, dict, dict]:
    devices = []
    seen_sites = set()
    for sn, device in client.devices.items():
        site_id = device.get("site_id")
        if (
            device.get("type") == "solarbank"
            and site_id
            and any(f"solar_power_{n}" in device for n in range(1, 5))
            and site_id not in seen_sites
        ):
            seen_sites.add(site_id)
            devices.append((site_id, sn, device, client.sites.get(site_id, {})))
    if not devices:
        raise RuntimeError("No Solarbank with PV input data was found in this account.")
    if len(devices) == 1:
        return devices[0]
    print("\nSolarbank systems:")
    for index, (site_id, _sn, device, site) in enumerate(devices, start=1):
        name = site.get("site_name") or site.get("name") or device.get("name") or site_id
        print(f"  {index}. {name}")
    while True:
        try:
            selected = int(input("Choose a system number: "))
            if 1 <= selected <= len(devices):
                return devices[selected - 1]
        except ValueError:
            pass
        print(f"Enter a number from 1 to {len(devices)}.")


async def export_range(start: date, end: date) -> None:
    email, password, country = credentials()
    raw_records: list[dict[str, Any]] = []
    http_records: list[dict[str, Any]] = []

    def safe_headers(headers: Any) -> dict[str, str]:
        safe = {}
        for name, value in (headers or {}).items():
            lowered = name.lower()
            if any(marker in lowered for marker in ("token", "auth", "signature", "cookie", "secret", "key")):
                safe[name] = "[redacted]"
            else:
                safe[name] = str(value)
        return safe

    trace_config = TraceConfig()

    async def on_request_start(_session, trace_ctx, params):
        if ENDPOINT in str(params.url):
            trace_ctx.anker_http_trace = {
                "request": {
                    "method": params.method,
                    "url": str(params.url),
                    "headers": safe_headers(params.headers),
                },
                "chunks": [],
            }

    async def on_request_chunk_sent(_session, trace_ctx, params):
        record = getattr(trace_ctx, "anker_http_trace", None)
        if record is not None:
            record["chunks"].append(params.chunk)

    async def on_request_end(_session, trace_ctx, params):
        record = getattr(trace_ctx, "anker_http_trace", None)
        if record is None:
            return
        response = params.response
        body_bytes = await response.read()
        request_bytes = b"".join(record.pop("chunks"))
        record["request"]["body_text_sent"] = request_bytes.decode("utf-8", errors="replace")
        record["response"] = {
            "status": response.status,
            "reason": response.reason,
            "headers": safe_headers(response.headers),
            "body_text": body_bytes.decode("utf-8", errors="replace"),
            "body_note": "aiohttp-decoded response body; automatic decompression is enabled",
        }
        http_records.append(record)

    trace_config.on_request_start.append(on_request_start)
    trace_config.on_request_chunk_sent.append(on_request_chunk_sent)
    trace_config.on_request_end.append(on_request_end)

    async with ClientSession(trace_configs=[trace_config]) as session:
        client = api.AnkerSolixApi(email, password, country, session, LOGGER)
        await client.update_sites()
        await client.update_device_details()
        _site_id, device_sn, device, site = choose_solarbank(client)

        site_name = site.get("site_name") or site.get("name") or device.get("name") or "Solarbank"
        output_dir = Path(__file__).resolve().parent / "exports" / (
            f"pv_statistics_{start:%Y%m%d}_to_{end:%Y%m%d}_"
            f"{datetime.now().astimezone():%Y%m%d_%H%M%S_%f}"
        )
        output_dir.mkdir(parents=True, exist_ok=False)
        curve_path = output_dir / "pv_statistics_curve.csv"
        summary_path = output_dir / "pv_statistics_daily_totals.csv"
        raw_path = output_dir / "statistics_pv_responses.jsonl"
        http_path = output_dir / "statistics_pv_http_trace.jsonl"
        status_path = output_dir / "query_status.jsonl"

        original_request = client.apisession.request

        async def traced_request(method, endpoint, *, headers=None, json=None):
            result = await original_request(method, endpoint, headers=headers, json=json)
            if endpoint == ENDPOINT:
                raw_records.append({
                    "request": {"method": method.upper(), "endpoint": endpoint, "json": json},
                    "response": result,
                })
            return result

        client.apisession.request = traced_request

        day_count = (end - start).days + 1
        print(f"System: {site_name}")
        print(f"Range: {start.isoformat()} through {end.isoformat()} (inclusive)")
        print(f"Endpoint: {ENDPOINT}")
        print(f"Requesting one daily curve per date ({day_count} request(s)).")
        print(f"Requests are spaced {REQUEST_DELAY_SECONDS:g}s apart.")
        print(f"Export folder: {output_dir}")

        previous_request = None
        loop = asyncio.get_running_loop()
        failures = 0
        with (
            curve_path.open("w", newline="", encoding="utf-8-sig") as curve_file,
            summary_path.open("w", newline="", encoding="utf-8-sig") as summary_file,
            status_path.open("w", encoding="utf-8") as status_file,
        ):
            curve_writer = csv.DictWriter(
                curve_file,
                fieldnames=("date", "time", "power_w", "raw_point"),
            )
            summary_writer = csv.DictWriter(
                summary_file,
                fieldnames=("date", "solar_generation", "energy_unit", "max_power", "generation_time", "raw_summary"),
            )
            curve_writer.writeheader()
            summary_writer.writeheader()

            for index in range(day_count):
                current_day = start + timedelta(days=index)
                day_text = current_day.isoformat()
                print(f"Fetching {day_text} ({index + 1}/{day_count})")
                if previous_request is not None:
                    await asyncio.sleep(
                        max(0.0, REQUEST_DELAY_SECONDS - (loop.time() - previous_request))
                    )
                previous_request = loop.time()
                record_start = len(raw_records)
                request_body = {
                    "sn": device_sn,
                    "type": "day",
                    "start": day_text,
                    # The endpoint's documented daily request leaves `end` empty.
                    "end": "",
                    "version": "1",
                }
                try:
                    envelope = await client.apisession.request(
                        "post", ENDPOINT, json=request_body
                    )
                    result = envelope.get("data") or {}
                    if len(raw_records) > record_start:
                        raw_records[-1]["parsed_result"] = result
                    curve = result.get("curve") or []
                    for point in curve:
                        if not isinstance(point, dict):
                            continue
                        curve_writer.writerow({
                            "date": day_text,
                            "time": point.get("time", ""),
                            "power_w": point.get("power", point.get("value", "")),
                            "raw_point": json.dumps(point, ensure_ascii=False, separators=(",", ":")),
                        })
                    summary_writer.writerow({
                        "date": day_text,
                        "solar_generation": result.get("solarGeneraion", ""),
                        "energy_unit": result.get("energyUnit", ""),
                        "max_power": result.get("maxPower", ""),
                        "generation_time": result.get("generationTime", ""),
                        "raw_summary": json.dumps(
                            {key: value for key, value in result.items() if key not in ("curve", "energy")},
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                    })
                    curve_file.flush()
                    summary_file.flush()
                    print(f"  {len(curve)} curve point(s); daily generation: {result.get('solarGeneraion', 'not provided')} kWh")
                except Exception as error:
                    status_file.write(json.dumps({
                        "date": day_text,
                        "endpoint": ENDPOINT,
                        "error": f"{type(error).__name__}: {error}",
                    }, ensure_ascii=False) + "\n")
                    status_file.flush()
                    failures += 1
                    print(f"  Request failed ({type(error).__name__}); see {status_path.name}.")

        raw_path.write_text(
            "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in raw_records),
            encoding="utf-8",
        )
        http_path.write_text(
            "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in http_records),
            encoding="utf-8",
        )
        if failures == 0:
            status_path.unlink()
        print(f"Saved PV curve to {curve_path.name}.")
        print(f"Saved daily totals to {summary_path.name}.")
        print(f"Saved {len(raw_records)} raw request/response record(s) to {raw_path.name}.")
        print(f"Saved {len(http_records)} HTTP transport trace record(s) to {http_path.name}.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", help="inclusive start date (YYYY-MM-DD)")
    parser.add_argument("--end", help="inclusive end date (YYYY-MM-DD)")
    args = parser.parse_args()
    start = datetime.strptime(args.start, "%Y-%m-%d").date() if args.start else ask_date(
        "Start date (YYYY-MM-DD): "
    )
    end = datetime.strptime(args.end, "%Y-%m-%d").date() if args.end else ask_date(
        "End date (YYYY-MM-DD): "
    )
    if end < start:
        parser.error("end date must be on or after start date")
    asyncio.run(export_range(start, end))


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
    try:
        main()
    except KeyboardInterrupt:
        print("\nCancelled; completed requests remain in the export folder.")
    except Exception as error:
        print(f"\nPV statistics export failed ({type(error).__name__}): {error}")
        raise SystemExit(1) from error
