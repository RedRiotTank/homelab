"""NPM access-list and proxy-host assertions for DR staging.

The functions operate on the restored NPM SQLite database inside the target.
They never contain real domains or CIDRs; policies are passed from the node
profile at runtime.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class NPMError(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _decode_domains(value: Any) -> list[str]:
    try:
        domains = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    return [str(item) for item in domains] if isinstance(domains, list) else []


def enforce_access_lists(
    db_path: str,
    policies: list[dict[str, Any]],
) -> dict[str, Any]:
    """Create/refresh each named access list and attach it to its hosts."""
    if not policies:
        return {"access_lists": [], "hosts_updated": []}
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    updated: list[str] = []
    lists: list[str] = []
    try:
        for policy in policies:
            name = str(policy.get("name") or "").strip()
            allow = [str(item) for item in policy.get("allow") or []]
            hosts = [str(item) for item in policy.get("hosts") or []]
            if not name or not allow or not hosts:
                raise NPMError(
                    "NPM access-list policy requires name, allow and hosts"
                )
            row = con.execute(
                "SELECT id FROM access_list WHERE name = ? AND is_deleted = 0",
                (name,),
            ).fetchone()
            now = _now()
            if row is None:
                cursor = con.execute(
                    """
                    INSERT INTO access_list(
                        created_on, modified_on, owner_user_id, is_deleted,
                        name, meta, satisfy_any, pass_auth
                    ) VALUES(?, ?, 1, 0, ?, '{}', 0, 0)
                    """,
                    (now, now, name),
                )
                list_id = int(cursor.lastrowid)
            else:
                list_id = int(row["id"])
                con.execute(
                    "UPDATE access_list SET modified_on = ?, pass_auth = 0 "
                    "WHERE id = ?",
                    (now, list_id),
                )
            con.execute(
                "DELETE FROM access_list_client WHERE access_list_id = ?",
                (list_id,),
            )
            for address in allow:
                con.execute(
                    """
                    INSERT INTO access_list_client(
                        created_on, modified_on, access_list_id,
                        address, directive, meta
                    ) VALUES(?, ?, ?, ?, 'allow', '{}')
                    """,
                    (now, now, list_id, address),
                )
            for host in hosts:
                found = False
                rows = con.execute(
                    "SELECT id, domain_names FROM proxy_host"
                ).fetchall()
                for proxy in rows:
                    if host in _decode_domains(proxy["domain_names"]):
                        con.execute(
                            "UPDATE proxy_host SET access_list_id = ? WHERE id = ?",
                            (list_id, int(proxy["id"])),
                        )
                        updated.append(host)
                        found = True
                if not found:
                    raise NPMError(f"NPM proxy host not found: {host}")
            lists.append(name)
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return {"access_lists": lists, "hosts_updated": updated}


def verify_proxy_hosts(db_path: str, hosts: list[str]) -> dict[str, Any]:
    if not hosts:
        return {"hosts": []}
    con = sqlite3.connect(db_path)
    try:
        rows = con.execute("SELECT domain_names FROM proxy_host").fetchall()
    finally:
        con.close()
    present: set[str] = set()
    for row in rows:
        present.update(_decode_domains(row[0]))
    missing = [host for host in hosts if host not in present]
    if missing:
        raise NPMError("missing NPM proxy host(s): " + ", ".join(missing))
    return {"hosts": hosts}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="npm-dr-policy")
    parser.add_argument(
        "--db",
        default="/var/lib/docker/volumes/npm_data/_data/database.sqlite",
    )
    parser.add_argument("--policies-json", default="[]")
    parser.add_argument("--required-hosts-json", default="[]")
    args = parser.parse_args(argv)
    policies = json.loads(args.policies_json or "[]")
    required = json.loads(args.required_hosts_json or "[]")
    if not Path(args.db).exists():
        raise SystemExit(f"NPM database not found: {args.db}")
    result = enforce_access_lists(args.db, policies)
    result.update(verify_proxy_hosts(args.db, required))
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
