"""Make the password hash for the web page login (#60).

Asks for the password twice (not shown while typing) and prints the line
to paste into .env. Only the hash goes into .env, never the password.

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

# scripts/hash_password.py -> parents[1] = repo root. Use the back end's own
# function, so the script and the login check always use the same format.
REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.auth import hash_password  # noqa: E402  (after the path change on purpose)

MIN_LENGTH = 12  # a shared login used by several people: make it long


def main() -> int:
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
