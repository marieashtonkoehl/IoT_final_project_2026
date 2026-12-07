"""Make the password hash for the web page login (#60).

!! ON THE PI THE LOGIN IS ALREADY SET. Don't run this there to "fix" a
!! login: ask the team for the shared password (shared privately). A new hash
!! replaces the password for EVERYONE and logs everyone out. Only change it
!! when the whole team agreed, and then share the new password privately.
!! Fine to use for your own .env on your laptop (local tests).

Asks for the password twice (not shown while typing) and prints the line
to paste into .env. Only the hash goes into .env, never the password.
It never changes .env itself. If .env already has a hash, it asks first.

Run it from the repo folder, venv on:
    python scripts/hash_password.py

Then paste the printed line into .env (replace the old OPERATOR_PASSWORD_HASH=
line), set OPERATOR_USERNAME, and restart the back end:
    sudo systemctl restart pollinator-backend

The hash is in single quotes on purpose: it contains "$", and Docker Compose
reads the same .env (deploy/.env is a link to it) and would treat "$..." as a
variable. In single quotes both Compose and the back end read it as it is.
"""

import getpass
import sys
from pathlib import Path

from dotenv import dotenv_values

# scripts/hash_password.py -> parents[1] = repo root. Use the back end's own
# function, so the script and the login check always use the same format.
REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.auth import hash_password  # noqa: E402  (after the path change on purpose)

MIN_LENGTH = 12  # a shared login used by several people: make it long


def already_set() -> bool:
    """True if .env already has an OPERATOR_PASSWORD_HASH (e.g. on the Pi)."""
    env_file = REPO_ROOT / ".env"
    if not env_file.exists():
        return False
    return bool((dotenv_values(env_file).get("OPERATOR_PASSWORD_HASH") or "").strip())


def main() -> int:
    if already_set():
        print(
            "!! .env already has OPERATOR_PASSWORD_HASH: the shared login is set.\n"
            "!! A new hash changes the password for EVERYONE and logs everyone out.\n"
            "!! Forgot the password? Ask the team instead.",
            file=sys.stderr,
        )
        if input("Type 'change' to make a new hash anyway: ").strip() != "change":
            print("Nothing changed.", file=sys.stderr)
            return 1
    password = getpass.getpass("New web page password: ")
    if len(password) < MIN_LENGTH:
        print(f"Too short: use at least {MIN_LENGTH} characters.", file=sys.stderr)
        return 1
    if getpass.getpass("Same password again: ") != password:
        print("The two passwords are not the same. Nothing changed.", file=sys.stderr)
        return 1
    print("Hashing (takes a moment)...", file=sys.stderr)
    print("\nPaste this line into .env:\n", file=sys.stderr)
    print(f"OPERATOR_PASSWORD_HASH='{hash_password(password)}'")
    return 0


if __name__ == "__main__":
    sys.exit(main())
