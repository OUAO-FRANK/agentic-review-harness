"""Local operator commands for an initialized DiffLedger database."""
import argparse
import getpass
import json
import os
import re
import warnings

from . import schema
from .auth import ROLE_PERMISSIONS, hash_password
from .maintenance import status
from .postgres_store import create_store


def _name(value):
    if not re.fullmatch(r"[\w@.-]{1,128}", value) or value in (".", ".."):
        raise argparse.ArgumentTypeError("expected a name of 1 to 128 letters, digits, @, _, . or -")
    return value


def _new_password():
    with warnings.catch_warnings():
        # Refuse the getpass fallback to unmasked stdin.
        warnings.simplefilter("error", getpass.GetPassWarning)
        password = getpass.getpass("New password: ")
        if password != getpass.getpass("Confirm password: "):
            raise ValueError("passwords do not match")
    return hash_password(password)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="command", required=True)
    member = actions.add_parser("member", help="Create an account or update an existing membership")
    member.add_argument("--username", type=_name, required=True)
    member.add_argument("--role", choices=sorted(ROLE_PERMISSIONS), required=True)
    member.add_argument("--existing", action="store_true", help="Use an existing identity without changing its password")
    repo = actions.add_parser("grant-repository", help="Add to the tenant allowlist or change repair permission")
    repo.add_argument("--repository", required=True)
    repo.add_argument("--allow-repair", action="store_true", help="Allow verified previews with an explicit policy")
    install = actions.add_parser("bind-installation", help="Bind an independently verified GitHub App installation")
    install.add_argument("--id", type=int, required=True)
    install.add_argument("--account", required=True)
    for command in (member, repo, install):
        command.add_argument("--tenant", type=_name, required=True)
    args = parser.parse_args(argv)

    path = os.environ.get("EVOAGENT_DB_PATH", "evoagent.db")
    url = os.environ.get("EVOAGENT_DATABASE_URL", "")
    try:
        current = status(path, url)["schema_version"]
    except FileNotFoundError:
        current = None
    if current != schema.VERSION:
        raise SystemExit("Check the database target and run python -m evoagent.maintenance migrate first")
    actor = "local:" + getpass.getuser()
    db = create_store(url, path)
    try:
        if args.command == "member":
            password_hash = None if args.existing else _new_password()
            db.enroll_member(args.tenant, args.username, args.role, actor=actor, password_hash=password_hash)
        elif args.command == "grant-repository":
            db.grant_repository(args.tenant, args.repository, args.allow_repair, actor=actor)
        else:
            db.save_installation(args.id, args.account, args.tenant, actor=actor)
    except (EOFError, getpass.GetPassWarning):
        raise SystemExit("Use an interactive terminal for account creation") from None
    except ValueError as error:
        raise SystemExit(str(error)) from None
    finally:
        if url:
            db.close()
    print(json.dumps({"tenant": args.tenant, "operation": args.command, "ok": True}))


if __name__ == "__main__":
    main()
