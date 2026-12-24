#!/usr/bin/env python3
# Copyright 2026 PackDB Contributors
#
# Licensed under the Apache License, Version 2.0
"""Fail unless an ignored advisory is still inside its reviewed exception.

`scripts/oss-ci.sh security` passes one `--ignore` to `cargo audit`. That flag
has no owner, scope or end date, so this check supplies them: it fails once the
exception expires, or when a crate outside the reviewed list starts depending
on the affected package.

Consumers are read from `Cargo.lock`, which records every resolved edge for all
features and targets. `cargo tree` shows only the edges its flags select.

    check_advisory_exceptions.py RUSTSEC-ID   # check the exception against Cargo.lock
    check_advisory_exceptions.py --self-test  # controls only
"""

from __future__ import annotations

import datetime
import sys
import tomllib
from pathlib import Path
from typing import NamedTuple

CRATES_IO = "registry+https://github.com/rust-lang/crates.io-index"

# First UTC day on which the exception no longer applies.
EXPIRES = datetime.date(2027, 3, 31)


class AdvisoryException(NamedTuple):
    advisory: str
    crate: str
    owner: str
    expires: datetime.date
    # Exact names, not a prefix: a new consumer needs its own review.
    consumers: frozenset[str]


EXCEPTION = AdvisoryException(
    advisory="RUSTSEC-2026-0543",  # chrono is unmaintained; no patched version
    crate="chrono",
    owner="Alex Araujo",
    expires=EXPIRES,
    consumers=frozenset({"arrow-arith", "arrow-array", "arrow-cast", "arrow-csv", "arrow-json"}),
)


class Rejected(Exception):
    """The exception does not cover the current lockfile."""


def locked_packages(lock_text: str) -> list[dict]:
    try:
        packages = tomllib.loads(lock_text).get("package")
    except tomllib.TOMLDecodeError as error:
        raise Rejected(f"unreadable lock: {error}") from error
    if not isinstance(packages, list) or not packages:
        raise Rejected("unreadable lock: no package list")
    for package in packages:
        if not (isinstance(package, dict) and isinstance(package.get("name"), str)
                and isinstance(package.get("version"), str)
                and isinstance(package.get("dependencies", []), list)):
            raise Rejected("unreadable lock: malformed package entry")
    return packages


def resolve(entry: object, packages: list[dict]) -> dict:
    """The package named by a `name[ version[ (source)]]` dependency entry."""
    if not isinstance(entry, str) or not entry.strip():
        raise Rejected(f"unreadable lock: malformed dependency entry {entry!r}")
    name, version, source = (entry.split(" ", 2) + [None, None])[:3]
    matches = [
        p for p in packages
        if p["name"] == name
        and version in (None, p["version"])
        and (source is None or source == f"({p.get('source')})")
    ]
    if len(matches) != 1:
        raise Rejected(f"ambiguous: dependency entry {entry!r} matches {len(matches)} packages")
    return matches[0]


def check(lock_text: str, advisory: str, today: datetime.date,
          exception: AdvisoryException = EXCEPTION) -> list[str]:
    """The direct consumers covered by the exception; raises Rejected if it does not hold."""
    if advisory != exception.advisory:
        raise Rejected(f"unknown ID: no reviewed exception for {advisory}")
    if today >= exception.expires:
        raise Rejected(f"expired: the {advisory} exception ended on {exception.expires}; "
                       f"{exception.owner} must renew or remove it")

    packages = locked_packages(lock_text)
    affected = [p for p in packages if p["name"] == exception.crate]
    if not affected:
        raise Rejected(f"stale exception: {exception.crate} is not locked")
    if len(affected) > 1:
        versions = ", ".join(p["version"] for p in affected)
        raise Rejected(f"ambiguous: more than one {exception.crate} is locked ({versions})")
    if affected[0].get("source") != CRATES_IO:
        raise Rejected(f"wrong source: {exception.crate} is not from crates.io")

    # Every entry is resolved, so an unresolvable one cannot hide a consumer.
    consumers = [p for p in packages
                 if any([resolve(entry, packages) is affected[0]
                         for entry in p.get("dependencies", [])])]
    if not consumers:
        raise Rejected(f"stale exception: nothing depends on {exception.crate}")
    for package in consumers:
        label = f"{package['name']} {package['version']}"
        if package["name"] not in exception.consumers:
            raise Rejected(f"out of scope: {label} depends on {exception.crate}")
        if package.get("source") != CRATES_IO:
            raise Rejected(f"wrong source: {label} is not from crates.io")
    return sorted(p["name"] for p in consumers)


def self_test() -> None:
    def package(name, *dependencies, version="1.0.0", source=CRATES_IO):
        lines = ["[[package]]", f'name = "{name}"', f'version = "{version}"']
        if source:
            lines.append(f'source = "{source}"')
        lines.append(f"dependencies = [{', '.join(repr(d) for d in dependencies)}]")
        return "\n".join(lines) + "\n"

    def lock(*packages):
        return "version = 4\n\n" + "\n".join(packages)

    advisory = EXCEPTION.advisory
    day = datetime.timedelta(days=1)
    valid_day = EXPIRES - day
    chrono = package("chrono")
    arrows = [package(name, "chrono") for name in sorted(EXCEPTION.consumers)]
    baseline = lock(chrono, *arrows)

    def fails(needle, text, today=valid_day, requested=advisory):
        try:
            found = check(text, requested, today)
        except Rejected as rejected:
            assert needle in str(rejected), f"expected {needle!r}, got {str(rejected)!r}"
        else:
            raise AssertionError(f"expected {needle!r}, but passed with {found}")

    assert check(baseline, advisory, valid_day) == sorted(EXCEPTION.consumers)

    fails("expired", baseline, today=EXPIRES)
    fails("expired", baseline, today=EXPIRES + day)
    fails("unknown ID", baseline, requested="RUSTSEC-2000-0001")

    fails("out of scope: other", lock(chrono, *arrows, package("other", "chrono")))
    fails("out of scope: arrow-new", lock(chrono, *arrows, package("arrow-new", "chrono")))
    fails("out of scope: member", lock(chrono, *arrows, package("member", "chrono", source=None)))
    # The lock does not mark optional or target-specific edges, so a consumer
    # behind one looks like this: reachable only through another package.
    fails("out of scope: platform",
          lock(chrono, *arrows, package("parent", "platform"), package("platform", "chrono")))

    fails("wrong source: arrow-csv", lock(
        chrono, *(a for a in arrows if '"arrow-csv"' not in a),
        package("arrow-csv", "chrono", source=None)))
    fails("wrong source: chrono", lock(
        package("chrono", source="git+https://example.com/chrono#0"), *arrows))

    second = package("chrono", version="2.0.0")
    fails("more than one chrono", lock(chrono, second, *arrows))
    fails("matches 0 packages", lock(chrono, *arrows, package("other", "missing")))
    fails("matches 2 packages", lock(
        chrono, *arrows, package("dup"), package("dup", version="2.0.0"), package("other", "dup")))
    qualified = [package(name, "chrono 1.0.0", f"dup 2.0.0 ({CRATES_IO})")
                 for name in sorted(EXCEPTION.consumers)]
    assert check(lock(chrono, package("dup"), package("dup", version="2.0.0"), *qualified),
                 advisory, valid_day) == sorted(EXCEPTION.consumers)

    fails("chrono is not locked", lock(package("other")))
    fails("nothing depends on chrono", lock(chrono, package("other")))

    fails("unreadable lock", "[[package]\n")
    fails("unreadable lock", "")
    fails("unreadable lock", "version = 4\npackage = []\n")
    fails("unreadable lock", '[[package]]\nversion = "1.0.0"\n')
    print("advisory exceptions: negative controls passed")


def main(argv: list[str]) -> int:
    if argv == ["--self-test"]:
        self_test()
        return 0
    if len(argv) != 1 or argv[0].startswith("-"):
        print("usage: check_advisory_exceptions.py RUSTSEC-ID | --self-test", file=sys.stderr)
        return 2
    lock_path = Path(__file__).resolve().parents[1] / "Cargo.lock"
    today = datetime.datetime.now(datetime.timezone.utc).date()
    try:
        try:
            lock_text = lock_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            raise Rejected(f"unreadable lock: {error}") from error
        consumers = check(lock_text, argv[0], today)
    except Rejected as rejected:
        print(f"advisory exceptions: {rejected}", file=sys.stderr)
        return 1
    print(f"advisory exceptions: {argv[0]} is excepted until {EXPIRES} (owner {EXCEPTION.owner}) for "
          f"{EXCEPTION.crate} via {', '.join(consumers)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
