
#!/usr/bin/env python3
# AuctionMin dual-account exporter
# Python standard library only.

import argparse
import csv
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path


# ------------------------------------------------------------
# CONFIGURATION
# ------------------------------------------------------------

REPO_DIR = Path(
    r"C:\Users\desktop\Documents\GitHub\wow-ah-trading-data"
)

ACCOUNTS = {
    "Account_1": Path(
        r"C:\Program Files (x86)\World of Warcraft\_forever_\WTF\Account\1193838077#1\SavedVariables\AuctionMin.lua"
    ),
    "Account_2": Path(
        r"C:\Program Files (x86)\World of Warcraft\_forever_\WTF\Account\1177623753#1\SavedVariables\AuctionMin.lua"
    ),
}

# Find Git supplied with GitHub Desktop.
# No need to add Git to the Windows PATH.

GIT_CANDIDATES = [
    Path(os.environ.get("LOCALAPPDATA", ""))
    / "GitHubDesktop"
    / "app-4.0.1"
    / "resources"
    / "app"
    / "git"
    / "cmd"
    / "git.exe",

    Path(os.environ.get("LOCALAPPDATA", ""))
    / "GitHubDesktop"
    / "app-4.0.1"
    / "resources"
    / "app"
    / "git"
    / "ucrt64"
    / "bin"
    / "git.exe",
]


def find_git():
    # First check the standard Windows PATH.
    from_path = __import__("shutil").which("git")

    if from_path:
        return Path(from_path)

    # Then check GitHub Desktop installations.
    for candidate in GIT_CANDIDATES:
        if candidate.is_file():
            return candidate

    raise FileNotFoundError(
        "Git executable was not found.\n"
        "Checked Windows PATH and GitHub Desktop locations."
    )


TRACKED_ITEMS = {
    12360: "Arcanite Bar",
    14342: "Mooncloth",
    20725: "Nexus Crystal",
    13468: "Black Lotus",
    12363: "Arcane Crystal",
    13463: "Dreamfoil",
    16203: "Greater Eternal Essence",
    12803: "Living Essence",
    274030: "Malleable Essence of Nature",
    12359: "Thorium Bar",
}

SECTIONS = ("items", "lots", "activity", "history")


# ------------------------------------------------------------
# LUA PARSER
# ------------------------------------------------------------

TOKEN_RE = re.compile(
    r"""(?P<SPACE>\s+)
      |(?P<LONGCOMMENT>--\[(?P<COMMENT_EQ>=*)\[.*?\](?P=COMMENT_EQ)\])
      |(?P<LINECOMMENT>--[^\n]*)
      |(?P<LONGSTRING>\[(?P<STRING_EQ>=*)\[.*?\](?P=STRING_EQ)\])
      |(?P<STRING>'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*")
      |(?P<NUMBER>[+-]?(?:0[xX][0-9a-fA-F]+|(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?))
      |(?P<IDENT>[A-Za-z_][A-Za-z0-9_]*)
      |(?P<SYMBOL>[{}\[\]=,;])
    """,
    re.VERBOSE | re.DOTALL,
)


class LuaParseError(Exception):
    pass


def decode_lua_string(token):
    if token.startswith("["):
        match = re.match(r"\[(=*)\[(.*)\]\1\]$", token, re.S)
        return match.group(2) if match else token

    body = token[1:-1]
    result = []
    i = 0

    escapes = {
        "a": "\a", "b": "\b", "f": "\f",
        "n": "\n", "r": "\r", "t": "\t",
        "v": "\v", "\\": "\\", '"': '"',
        "'": "'", "\n": "\n",
    }

    while i < len(body):
        if body[i] != "\\":
            result.append(body[i])
            i += 1
            continue

        i += 1
        if i >= len(body):
            break

        char = body[i]

        if char in escapes:
            result.append(escapes[char])
            i += 1
        elif char == "z":
            i += 1
            while i < len(body) and body[i].isspace():
                i += 1
        elif char == "x" and i + 2 < len(body):
            try:
                result.append(chr(int(body[i + 1:i + 3], 16)))
                i += 3
            except ValueError:
                result.append("x")
                i += 1
        elif char.isdigit():
            j = i
            while j < min(i + 3, len(body)) and body[j].isdigit():
                j += 1
            result.append(chr(int(body[i:j]) % 256))
            i = j
        else:
            result.append(char)
            i += 1

    return "".join(result)


def tokenize(text):
    position = 0
    tokens = []

    while position < len(text):
        match = TOKEN_RE.match(text, position)

        if not match:
            excerpt = text[position:position + 80].replace("\n", "\\n")
            raise LuaParseError(
                f"Unexpected text at offset {position}: {excerpt!r}"
            )

        kind = match.lastgroup
        value = match.group()
        position = match.end()

        if kind not in ("SPACE", "LINECOMMENT", "LONGCOMMENT"):
            tokens.append((kind, value))

    tokens.append(("EOF", ""))
    return tokens


class Parser:
    def __init__(self, tokens):
        self.tokens = tokens
        self.index = 0

    def peek(self):
        return self.tokens[self.index]

    def pop(self, expected=None):
        token = self.tokens[self.index]

        if expected and token[0] != expected and token[1] != expected:
            raise LuaParseError(
                f"Expected {expected}, got {token[0]} {token[1]!r}"
            )

        self.index += 1
        return token

    def parse_value(self):
        kind, value = self.peek()

        if value == "{":
            return self.parse_table()

        if kind in ("STRING", "LONGSTRING"):
            self.pop()
            return decode_lua_string(value)

        if kind == "NUMBER":
            self.pop()
            try:
                if value.lower().lstrip("+-").startswith("0x"):
                    return int(value, 0)
                if any(char in value for char in ".eE"):
                    return float(value)
                return int(value)
            except ValueError:
                return float(value)

        if kind == "IDENT":
            self.pop()

            if value == "true":
                return True
            if value == "false":
                return False
            if value == "nil":
                return None

            raise LuaParseError(
                f"Unsupported Lua identifier value: {value}"
            )

        raise LuaParseError(
            f"Unexpected value token: {kind} {value!r}"
        )

    def parse_table(self):
        self.pop("{")
        result = {}
        array_index = 1

        while True:
            token = self.peek()

            if token[1] == "}":
                self.pop("}")
                break

            if token[0] == "EOF":
                raise LuaParseError(
                    "Unexpected end of file inside Lua table"
                )

            if token[1] == "[":
                self.pop("[")
                key = self.parse_value()
                self.pop("]")
                self.pop("=")
                result[key] = self.parse_value()

            elif (
                token[0] == "IDENT"
                and self.tokens[self.index + 1][1] == "="
            ):
                key = self.pop("IDENT")[1]
                self.pop("=")
                result[key] = self.parse_value()

            else:
                result[array_index] = self.parse_value()
                array_index += 1

            if self.peek()[1] in (",", ";"):
                self.pop()
            elif self.peek()[1] != "}":
                raise LuaParseError(
                    f"Expected comma, semicolon or closing brace; got {self.peek()}"
                )

        return result


def find_db(text):
    match = re.search(r"\bAuctionMinDB\s*=", text)

    if not match:
        raise LuaParseError("AuctionMinDB = was not found")

    parser = Parser(tokenize(text[match.end():]))
    database = parser.parse_value()

    if not isinstance(database, dict):
        raise LuaParseError("AuctionMinDB root is not a Lua table")

    return database


# ------------------------------------------------------------
# DATA HELPERS
# ------------------------------------------------------------

def jsonable(value):
    if isinstance(value, dict):
        return {
            str(key): jsonable(item)
            for key, item in value.items()
        }

    if isinstance(value, list):
        return [jsonable(item) for item in value]

    return value


def get_value(record, index):
    if isinstance(record, dict):
        return record.get(index, record.get(str(index)))

    if isinstance(record, list):
        return record[index - 1] if len(record) >= index else None

    return None


def as_number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def write_csv(path, headers, rows):
    with path.open(
        "w",
        newline="",
        encoding="utf-8-sig"
    ) as file:
        writer = csv.DictWriter(
            file,
            fieldnames=headers,
            extrasaction="ignore"
        )
        writer.writeheader()
        writer.writerows(rows)


# ------------------------------------------------------------
# EXPORT ONE ACCOUNT
# ------------------------------------------------------------

def export_account(account_name, source, output_dir):
    print()
    print("=" * 65)
    print(f"ACCOUNT: {account_name}")
    print("=" * 65)

    if not source.is_file():
        raise FileNotFoundError(
            f"AuctionMin.lua not found: {source}"
        )

    print(f"Source: {source}")
    print(f"Size: {source.stat().st_size:,} bytes")

    # Parse everything before touching existing export files.
    text = source.read_text(encoding="utf-8-sig")
    database = find_db(text)

    realms = database.get("realms")

    if not isinstance(realms, dict) or not realms:
        raise LuaParseError(
            "The top-level realms table is missing or empty"
        )

    realm_key, market_db = next(iter(realms.items()))

    if not isinstance(market_db, dict):
        raise LuaParseError(
            f"Realm {realm_key!r} is not a table"
        )

    output_dir.mkdir(parents=True, exist_ok=True)

    # SQLite full database export.
    sqlite_path = output_dir / "AuctionMin.sqlite"

    with sqlite3.connect(sqlite_path) as connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS sections (
                section TEXT PRIMARY KEY,
                data_json TEXT NOT NULL
            )
        """)

        connection.execute("DELETE FROM sections")

        for section, value in database.items():
            connection.execute(
                "INSERT INTO sections VALUES (?, ?)",
                (
                    str(section),
                    json.dumps(
                        jsonable(value),
                        ensure_ascii=False,
                        separators=(",", ":")
                    )
                )
            )

        connection.execute("""
            CREATE TABLE IF NOT EXISTS realm_sections (
                realm TEXT,
                section TEXT,
                data_json TEXT NOT NULL,
                PRIMARY KEY (realm, section)
            )
        """)

        connection.execute("DELETE FROM realm_sections")

        for rkey, rdata in realms.items():
            if not isinstance(rdata, dict):
                continue

            for section, value in rdata.items():
                connection.execute(
                    "INSERT INTO realm_sections VALUES (?, ?, ?)",
                    (
                        str(rkey),
                        str(section),
                        json.dumps(
                            jsonable(value),
                            ensure_ascii=False,
                            separators=(",", ":")
                        )
                    )
                )

        for section in SECTIONS:
            value = market_db.get(section, {})

            if not isinstance(value, dict):
                continue

            table = f"{section}_records"

            connection.execute(f'DROP TABLE IF EXISTS "{table}"')
            connection.execute(
                f'CREATE TABLE "{table}" '
                '(record_key TEXT PRIMARY KEY, data_json TEXT NOT NULL)'
            )

            rows = [
                (
                    str(key),
                    json.dumps(
                        jsonable(item),
                        ensure_ascii=False,
                        separators=(",", ":")
                    )
                )
                for key, item in value.items()
            ]

            connection.executemany(
                f'INSERT INTO "{table}" VALUES (?, ?)',
                rows
            )

    # Generic CSV files.
    for section in SECTIONS:
        value = market_db.get(section, {})

        if not isinstance(value, dict):
            continue

        rows = [
            {
                "key": str(key),
                "data_json": json.dumps(
                    jsonable(item),
                    ensure_ascii=False
                )
            }
            for key, item in value.items()
        ]

        write_csv(
            output_dir / f"{section}.csv",
            ["key", "data_json"],
            rows
        )

    # Tracked items summary.
    items = market_db.get("items", {})
    activity = market_db.get("activity", {})

    summary_rows = []

    for item_id, item_name in TRACKED_ITEMS.items():
        entry = (
            items.get(item_id, items.get(str(item_id)))
            if isinstance(items, dict)
            else None
        )

        act = (
            activity.get(item_id, activity.get(str(item_id)))
            if isinstance(activity, dict)
            else None
        )

        listed = get_value(entry, 1)
        updated = get_value(entry, 2)
        lowest = get_value(entry, 3)
        units = get_value(entry, 4)

        a1 = get_value(act, 1)
        a2 = get_value(act, 2)
        a3 = get_value(act, 3)

        rate = None
        amount = as_number(a1)
        seconds = as_number(a2)

        if amount is not None and seconds is not None and seconds >= 1500:
            rate = round(amount / seconds * 86400, 2)

        summary_rows.append({
            "item_id": item_id,
            "item_name": item_name,
            "listed_at_raw": listed,
            "updated_timestamp": updated,
            "lowest_buyout_raw": lowest,
            "listed_units": units,
            "activity_estimated_units": a1,
            "activity_observed_seconds": a2,
            "activity_timestamp": a3,
            "estimated_units_per_day_short_window": rate,
        })

    write_csv(
        output_dir / "tracked_items.csv",
        [
            "item_id",
            "item_name",
            "listed_at_raw",
            "updated_timestamp",
            "lowest_buyout_raw",
            "listed_units",
            "activity_estimated_units",
            "activity_observed_seconds",
            "activity_timestamp",
            "estimated_units_per_day_short_window",
        ],
        summary_rows
    )

    metadata = {
        "account": account_name,
        "source_file": str(source),
        "source_size_bytes": source.stat().st_size,
        "selected_realm": str(realm_key),
        "all_realms": [str(key) for key in realms],
        "root_sections": {
            str(key): len(value) if isinstance(value, dict) else None
            for key, value in database.items()
        },
        "realm_sections": {
            str(key): len(value) if isinstance(value, dict) else None
            for key, value in market_db.items()
        },
        "output_files": sorted(
            path.name for path in output_dir.iterdir()
            if path.is_file()
        ),
        "note": (
            "Activity values are addon estimates inferred from scans, "
            "not confirmed sales."
        )
    }

    (output_dir / "export_info.json").write_text(
        json.dumps(metadata, indent=2, ensure_ascii=False),
        encoding="utf-8"
    )

    print(f"Export completed: {output_dir}")
    print("Files: CSV, JSON, SQLite")

    return True


# ------------------------------------------------------------
# GIT
# ------------------------------------------------------------

def run_git(arguments, check=True):
    git_exe = find_git()

    result = subprocess.run(
        [str(git_exe), *arguments],
        cwd=REPO_DIR,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True
    )

    if check and result.returncode != 0:
        raise RuntimeError(
            result.stderr.strip() or result.stdout.strip()
            or f"Git command failed: {arguments}"
        )

    return result


def update_gitignore():
    gitignore = REPO_DIR / ".gitignore"

    required = [
        "*/Export_Data/AuctionMin.sqlite",
        "*/Export_Data/AuctionMin.sqlite-journal",
        "*/Export_Data/AuctionMin.sqlite-wal",
        "*/Export_Data/AuctionMin.sqlite-shm",
    ]

    existing = (
        gitignore.read_text(encoding="utf-8")
        if gitignore.exists()
        else ""
    )

    missing = [
        line for line in required
        if line not in existing.splitlines()
    ]

    if missing:
        with gitignore.open("a", encoding="utf-8", newline="\n") as file:
            if existing and not existing.endswith("\n"):
                file.write("\n")

            file.write(
                "\n# Local AuctionMin SQLite databases\n"
            )

            for line in missing:
                file.write(line + "\n")

        print(".gitignore updated")


def publish_to_github(dry_run=False, no_push=False):
    if not (REPO_DIR / ".git").is_dir():
        raise RuntimeError(
            f"Git repository not found: {REPO_DIR}\n"
            "Clone the GitHub repository into this folder first."
        )

    git_exe = find_git()
    print(f"Git executable: {git_exe}")
    print(f"Git version: {run_git(['--version']).stdout.strip()}")

    update_gitignore()

    paths = [
        ".gitignore",
        "Account_1/Export_Data",
        "Account_2/Export_Data",
    ]

    run_git(["add", "--", *paths])

    status = run_git(["status", "--short"])

    print()
    print("GIT STATUS:")
    print(status.stdout.strip() or "No changes")

    if dry_run:
        print()
        print("DRY RUN: no commit and no push performed.")
        return

    staged = run_git(
        ["diff", "--cached", "--quiet"],
        check=False
    )

    if staged.returncode == 0:
        print("No changes to commit.")
        return

    if staged.returncode != 1:
        raise RuntimeError("Could not inspect staged Git changes")

    run_git([
        "commit",
        "-m",
        "Update AuctionMin exports"
    ])

    print("Git commit created.")

    if no_push:
        print("Push skipped (--no-push).")
        return

    run_git(["push"])
    print("GitHub push completed successfully.")


# ------------------------------------------------------------
# MAIN
# ------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Export AuctionMin data from two WoW accounts."
    )

    parser.add_argument(
        "--no-push",
        action="store_true",
        help="Export and commit, but do not push to GitHub."
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Export and show Git changes without commit or push."
    )

    args = parser.parse_args()

    print("=" * 65)
    print("AUCTIONMIN DUAL-ACCOUNT EXPORTER")
    print("=" * 65)

    print(f"Repository: {REPO_DIR}")

    if not REPO_DIR.is_dir():
        print("ERROR: repository folder does not exist.", file=sys.stderr)
        return 2

    successful = []
    failed = []

    for account_name, source in ACCOUNTS.items():
        output_dir = (
            REPO_DIR / account_name / "Export_Data"
        )

        try:
            export_account(
                account_name,
                source,
                output_dir
            )
            successful.append(account_name)

        except Exception as error:
            failed.append((account_name, str(error)))

            print()
            print(f"ERROR in {account_name}: {error}")
            print("This account was skipped.")
            print("Its previous export files were not intentionally deleted.")

    print()
    print("=" * 65)
    print("EXPORT SUMMARY")
    print("=" * 65)

    print(f"Successful: {len(successful)}")
    for name in successful:
        print(f"  OK: {name}")

    print(f"Failed: {len(failed)}")
    for name, error in failed:
        print(f"  FAILED: {name}: {error}")

    if not successful:
        print("No account was exported. Git was not updated.")
        return 1

    try:
        publish_to_github(
            dry_run=args.dry_run,
            no_push=args.no_push
        )

    except Exception as error:
        print()
        print(f"GIT ERROR: {error}", file=sys.stderr)
        print(
            "Export files remain on the local computer.",
            file=sys.stderr
        )
        return 3

    print()
    print("=" * 65)
    print("FINISHED")
    print("=" * 65)

    if failed:
        print("WARNING: at least one account was skipped.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
