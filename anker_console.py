"""Print account, site, device, and energy data from the Anker Solix cloud."""

import asyncio
import argparse
import getpass
import json
import logging
import subprocess
import sys
from datetime import datetime
from pathlib import Path


# VS Code or a shell may launch this file with the system Python. Re-run it in
# the project environment, where aiohttp and anker-solix-api are installed.
PROJECT_PYTHON = Path(__file__).resolve().parent / ".venv" / "Scripts" / "python.exe"
if sys.prefix == sys.base_prefix and PROJECT_PYTHON.is_file():
    raise SystemExit(subprocess.call([str(PROJECT_PYTHON), __file__, *sys.argv[1:]]))

from aiohttp import ClientSession
from anker_solix_api import api
import keyring
from keyring.backends.Windows import WinVaultKeyring


LOGGER = logging.getLogger("anker_console")
KEYRING_SERVICE = "AnkerDownload.AnkerSolix"


def use_windows_credential_manager() -> None:
    """Require Windows Credential Manager; do not fall back to a file keyring."""
    if sys.platform != "win32":
        raise RuntimeError("Credential storage is configured for Windows only.")
    keyring.set_keyring(WinVaultKeyring())


def store_credentials() -> None:
    use_windows_credential_manager()
    email = input("Anker account email to store: ").strip()
    password = getpass.getpass("Anker account password to store: ")
    country = input("Country code (for example AT) [AT]: ").strip().upper() or "AT"
    if not email or not password:
        raise ValueError("Email and password must not be empty.")
    keyring.set_password(KEYRING_SERVICE, "email", email)
    keyring.set_password(KEYRING_SERVICE, "password", password)
    keyring.set_password(KEYRING_SERVICE, "country", country)
    print("Credentials saved to Windows Credential Manager for this Windows account.")


def clear_credentials() -> None:
    use_windows_credential_manager()
    for name in ("email", "password", "country"):
        try:
            keyring.delete_password(KEYRING_SERVICE, name)
        except keyring.errors.PasswordDeleteError:
            pass
    print("Saved Anker credentials removed from Windows Credential Manager.")


def read_credentials() -> tuple[str, str, str]:
    use_windows_credential_manager()
    email = keyring.get_password(KEYRING_SERVICE, "email")
    password = keyring.get_password(KEYRING_SERVICE, "password")
    country = keyring.get_password(KEYRING_SERVICE, "country") or "AT"
    if not email or not password:
        print("No saved Anker credentials found; enter them for this run.")
        email = input("Anker account email: ").strip()
        password = getpass.getpass("Anker account password: ")
        country = input("Country code (for example AT) [AT]: ").strip().upper() or "AT"
    return email, password, country


def write_json(path: Path, value: object) -> None:
    path.write_text(
        json.dumps(value, indent=2, ensure_ascii=False, default=str) + "\n",
        encoding="utf-8",
    )


def redact_usernames(value: object) -> object:
    """Keep email-style account identifiers out of local data exports."""
    if isinstance(value, dict):
        return {
            key: "[redacted]"
            if str(key).casefold() in {"email", "email_address", "username", "user_name"}
            or "@" in str(key)
            else redact_usernames(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_usernames(item) for item in value]
    return value


async def main() -> None:
    email, password, country = read_credentials()

    async with ClientSession() as session:
        client = api.AnkerSolixApi(email, password, country, session, LOGGER)
        await client.update_sites()
        await client.update_device_details()
        await client.update_site_details()
        await client.update_device_energy()

        project_dir = Path(__file__).resolve().parent
        timestamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S_%f")
        export_dir = project_dir / "exports" / f"anker_{timestamp}"
        export_dir.mkdir(parents=True, exist_ok=False)

        write_json(export_dir / "account.json", redact_usernames(client.account))
        write_json(export_dir / "sites.json", redact_usernames(client.sites))
        write_json(export_dir / "devices.json", redact_usernames(client.devices))
        print(f"Anker data saved to: {export_dir}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
    try:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument(
            "--store-credentials",
            action="store_true",
            help="save your email, password, and country in Windows Credential Manager",
        )
        parser.add_argument(
            "--clear-credentials",
            action="store_true",
            help="remove saved Anker credentials from Windows Credential Manager",
        )
        args = parser.parse_args()
        if args.store_credentials:
            store_credentials()
        elif args.clear_credentials:
            clear_credentials()
        else:
            asyncio.run(main())
    except KeyboardInterrupt:
        print("\nCancelled.")
    except Exception as error:
        print(f"\nAnker request failed ({type(error).__name__}): {error}")
        raise SystemExit(1) from error
