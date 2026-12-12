"""Download per-MPPT Anker Solarbank PV production history."""

import argparse
import asyncio
import csv
import getpass
import json
import logging
import subprocess
import sys
from collections import Counter
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any


# Run with the project environment even if VS Code starts the system Python.
PROJECT_PYTHON = Path(__file__).resolve().parent / ".venv" / "Scripts" / "python.exe"
if sys.prefix == sys.base_prefix and PROJECT_PYTHON.is_file():
    raise SystemExit(subprocess.call([str(PROJECT_PYTHON), __file__, *sys.argv[1:]]))

from aiohttp import ClientSession
from anker_solix_api import api
import keyring
from keyring.backends.Windows import WinVaultKeyring


LOGGER = logging.getLogger("anker_pv_export")
KEYRING_SERVICE = "AnkerDownload.AnkerSolix"
REQUEST_DELAY_SECONDS = 7.5
CSV_FIELDS = (
    "date",
    "source",
    "mppt",
    "mppt_name",
    "time",
    "power_w",
    "unit",
    "api_power_unit_label",
    "raw_point",
)


def read_credentials() -> tuple[str, str, str]:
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
        raw = input(prompt).strip()
        try:
            return datetime.strptime(raw, "%Y-%m-%d").date()
        except ValueError:
            print("Enter a date in YYYY-MM-DD format, for example 2026-06-30.")


def choose_site(client: api.AnkerSolixApi) -> tuple[str, str, dict, dict]:
    candidates = []
    for sn, device in client.devices.items():
        if device.get("type") != "solarbank":
            continue
        if not any(f"solar_power_{n}" in device for n in range(1, 5)):
            continue
        site_id = device.get("site_id")
        site = client.sites.get(site_id, {})
        if site_id and all(existing[0] != site_id for existing in candidates):
            candidates.append((site_id, sn, device, site))

    if not candidates:
        raise RuntimeError(
            "No Solarbank with PV input data was found. The account may not own "
            "the system, or the device may not expose per-input history."
        )
    if len(candidates) == 1:
        return candidates[0]

    print("\nSolarbank systems with PV inputs:")
    for index, (site_id, _sn, device, site) in enumerate(candidates, start=1):
        name = site.get("site_name") or site.get("name") or device.get("name") or site_id
        print(f"  {index}. {name}")
    while True:
        try:
            selected = int(input("Choose a system number: "))
            if 1 <= selected <= len(candidates):
                return candidates[selected - 1]
        except ValueError:
            pass
        print(f"Enter a number from 1 to {len(candidates)}.")


def interval_labels(points_by_curve: dict[str, list[str]]) -> str:
    intervals = Counter()
    for timestamps in points_by_curve.values():
        parsed = []
        for value in timestamps:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                try:
                    parsed.append(datetime.strptime(value, fmt))
                    break
                except ValueError:
                    continue
        parsed = sorted(set(parsed))
        intervals.update(
            int((right - left).total_seconds() // 60)
            for left, right in zip(parsed, parsed[1:])
            if 0 < (right - left).total_seconds() <= 3600
        )
    if not intervals:
        return "no sub-daily curve points were returned"
    common = sorted(intervals.items(), key=lambda item: (-item[1], item[0]))[:4]
    labels = []
    for minutes, count in common:
        if minutes % 1440 == 0:
            interval = f"{minutes // 1440} day(s)"
        elif minutes % 60 == 0:
            interval = f"{minutes // 60} hour(s)"
        else:
            interval = f"{minutes} min"
        labels.append(f"{interval} ({count} gaps)")
    return ", ".join(labels)


async def export_range(
    start: date,
    end: date,
    trace_date: date | None = None,
    trace_time: str = "10:00",
    trace_mppt: str = "PV1",
) -> None:
    email, password, country = read_credentials()
    async with ClientSession() as session:
        client = api.AnkerSolixApi(email, password, country, session, LOGGER)
        await client.update_sites()
        await client.update_device_details()
        site_id, device_sn, device, site = choose_site(client)

        site_name = site.get("site_name") or site.get("name") or "Solarbank"
        pv_names = device.get("pv_name") or {}
        project_dir = Path(__file__).resolve().parent
        stamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S_%f")
        export_dir = project_dir / "exports" / (
            f"pv_{start:%Y%m%d}_to_{end:%Y%m%d}_{stamp}"
        )
        export_dir.mkdir(parents=True, exist_ok=False)
        csv_path = export_dir / "pv_power_curves.csv"
        status_path = export_dir / "curve_query_status.jsonl"
        trace_path = export_dir / f"api_trace_{trace_date:%Y%m%d}_{trace_time.replace(':', '')}.json" if trace_date else None
        trace_records: list[dict[str, Any]] = []

        # Wrap only the energy-analysis request. Capture its JSON body and decoded
        # response, never headers (which may contain authentication material).
        original_request = client.apisession.request

        async def traced_request(method, endpoint, *, headers=None, json=None):
            result = await original_request(
                method, endpoint, headers=headers, json=json
            )
            is_energy_query = "site/energy_analysis" in endpoint
            is_trace_date = bool(
                json and json.get("start_time") == trace_date.isoformat()
                and json.get("end_time") == trace_date.isoformat()
            ) if trace_date else False
            is_trace_curve = bool(
                json and json.get("device_type") in ("solar_production", f"solar_production_{trace_mppt.lower()}")
            )
            if is_energy_query and is_trace_date and is_trace_curve:
                trace_records.append({
                    "request": {"method": method.upper(), "endpoint": endpoint, "json": json},
                    "response": result,
                })
            return result

        client.apisession.request = traced_request

        day_count = (end - start).days + 1
        request_count = day_count * 5
        estimated_minutes = max(0, request_count - 1) * REQUEST_DELAY_SECONDS / 60
        print(f"System: {site_name}")
        print(f"Range: {start.isoformat()} through {end.isoformat()} (inclusive)")
        print(f"Requesting up to {request_count} daily power-curve queries.")
        print(f"Minimum request pacing time: about {estimated_minutes:.1f} minutes.")
        print(
            f"Requests are spaced {REQUEST_DELAY_SECONDS:g}s apart to stay below "
            "the library's documented energy-query rate limit."
        )
        print(f"Export folder: {export_dir}")
        if trace_date:
            print(
                f"API trace: {trace_date.isoformat()} at {trace_time}, "
                f"whole system and {trace_mppt}; saved to {trace_path.name}."
            )

        point_counts = Counter()
        curves_by_source: dict[str, list[str]] = {}
        status_count = 0
        previous_request = None
        loop = asyncio.get_running_loop()

        with csv_path.open("w", newline="", encoding="utf-8-sig") as csv_file, status_path.open(
            "w", encoding="utf-8"
        ) as status_file:
            writer = csv.DictWriter(csv_file, fieldnames=CSV_FIELDS)
            writer.writeheader()

            for day_number in range(day_count):
                current_day = start + timedelta(days=day_number)
                day_text = current_day.isoformat()
                print(f"Fetching {day_text} ({day_number + 1}/{day_count})")
                request_day = datetime.combine(current_day, time.min).astimezone()
                query_list = [("system", "", "Whole-system PV", "solar_production")]
                query_list.extend(
                    (
                        "mppt",
                        f"PV{number}",
                        pv_names.get(f"pv{number}_name") or f"PV{number}",
                        f"solar_production_pv{number}",
                    )
                    for number in range(1, 5)
                )

                for source_type, mppt, mppt_name, device_type in query_list:
                    if previous_request is not None:
                        await asyncio.sleep(
                            max(0.0, REQUEST_DELAY_SECONDS - (loop.time() - previous_request))
                        )
                    previous_request = loop.time()
                    source = "system" if source_type == "system" else mppt
                    try:
                        response = await client.energy_analysis(
                            siteId=site_id,
                            deviceSn=device_sn,
                            rangeType="day",
                            startDay=request_day,
                            endDay=request_day,
                            devType=device_type,
                        )
                        if trace_date == current_day and (source_type == "system" or mppt == trace_mppt):
                            matching = next(
                                (record for record in reversed(trace_records)
                                 if record["request"]["json"].get("device_type") == device_type),
                                None,
                            )
                            if matching is not None:
                                matching["parsed_result"] = response
                                matching["requested_time"] = trace_time
                                matching["point_at_requested_time"] = next(
                                    (point for point in (response.get("power") or [])
                                     if str(point.get("time", "")).startswith(trace_time)),
                                    None,
                                )
                        points = response.get("power") or []
                        if not points:
                            status_file.write(
                                json.dumps(
                                    {
                                        "date": day_text,
                                        "source": source,
                                        "device_type": device_type,
                                        "status": "no power curve returned",
                                        "power_is_null": response.get("power") is None,
                                        "response_fields": list(response.keys()),
                                        "trend_unit": response.get("trend_unit"),
                                    },
                                    ensure_ascii=False,
                                )
                                + "\n"
                            )
                            status_count += 1
                            continue

                        for point in points:
                            if not isinstance(point, dict):
                                continue
                            time_text = str(point.get("time", ""))
                            timestamp = f"{day_text} {time_text}".strip()
                            writer.writerow(
                                {
                                    "date": day_text,
                                    "source": source,
                                    "mppt": mppt,
                                    "mppt_name": mppt_name,
                                    "time": time_text,
                                    "power_w": point.get("value", point.get("power", "")),
                                    "unit": response.get("trend_unit", ""),
                                    "api_power_unit_label": response.get("power_unit", ""),
                                    "raw_point": json.dumps(
                                        point, ensure_ascii=False, separators=(",", ":")
                                    ),
                                }
                            )
                            curves_by_source.setdefault(source, []).append(timestamp)
                            point_counts[source] += 1
                        csv_file.flush()
                    except Exception as error:
                        status_file.write(
                            json.dumps(
                                {
                                    "date": day_text,
                                    "source": source,
                                    "device_type": device_type,
                                    "error": f"{type(error).__name__}: {error}",
                                },
                                ensure_ascii=False,
                            )
                            + "\n"
                        )
                        status_file.flush()
                        status_count += 1
                        print(f"  {source}: request failed ({type(error).__name__})")

        total_points = sum(point_counts.values())
        print(f"Saved {total_points} power samples to {csv_path.name}.")
        print(f"Whole-system curve: {point_counts['system']} points.")
        for mppt_number in range(1, 5):
            source = f"PV{mppt_number}"
            print(f"{source} curve: {point_counts[source]} points.")
        print(f"Observed spacing: {interval_labels(curves_by_source)}.")
        if status_count:
            print(f"{status_count} queries returned no curve or failed; see {status_path.name}.")
        elif status_path.stat().st_size == 0:
            status_path.unlink()
        if trace_path:
            trace_path.write_text(
                json.dumps(
                    {
                        "note": "Request/decoded response for daily curve queries only; authentication headers are excluded.",
                        "trace_date": trace_date.isoformat(),
                        "requested_sample_time": trace_time,
                        "records": trace_records,
                    },
                    ensure_ascii=False,
                    indent=2,
                ) + "\n",
                encoding="utf-8",
            )
            print(f"Saved {len(trace_records)} request/response trace records to {trace_path.name}.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", help="inclusive start date (YYYY-MM-DD)")
    parser.add_argument("--end", help="inclusive end date (YYYY-MM-DD)")
    parser.add_argument("--trace-date", help="date to capture (defaults to start date)")
    parser.add_argument("--trace-time", default="10:00", help="sample time to highlight (default 10:00)")
    parser.add_argument("--trace-mppt", default="PV1", choices=[f"PV{i}" for i in range(1, 5)], help="MPPT curve to trace (default PV1)")
    args = parser.parse_args()

    start = datetime.strptime(args.start, "%Y-%m-%d").date() if args.start else ask_date(
        "Start date (YYYY-MM-DD): "
    )
    end = datetime.strptime(args.end, "%Y-%m-%d").date() if args.end else ask_date(
        "End date (YYYY-MM-DD): "
    )
    if end < start:
        parser.error("end date must be on or after start date")
    trace_date = datetime.strptime(args.trace_date, "%Y-%m-%d").date() if args.trace_date else start
    try:
        datetime.strptime(args.trace_time, "%H:%M")
    except ValueError:
        parser.error("--trace-time must be HH:MM, for example 10:00")
    if not start <= trace_date <= end:
        parser.error("--trace-date must be within the requested date range")
    asyncio.run(export_range(start, end, trace_date, args.trace_time, args.trace_mppt))


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
    try:
        main()
    except KeyboardInterrupt:
        print("\nCancelled; completed requests remain in the export folder.")
    except Exception as error:
        print(f"\nAnker PV export failed ({type(error).__name__}): {error}")
        raise SystemExit(1) from error
