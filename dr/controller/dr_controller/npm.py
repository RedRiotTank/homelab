"""NPM access-list and proxy-host assertions for DR staging.

The functions operate on the restored NPM SQLite database inside the target.
They never contain real domains or CIDRs; policies are passed from the node
profile at runtime.
"""

from __future__ import annotations

import argparse
import json
import re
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



_SHADOW_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def shadow_hostname(service: str, zone: str, prefix: str = "dr-") -> str:
    """Build the single-prefix shadow hostname ``<prefix><service>.<zone>``.

    Shadow names must stay one label below the zone so the existing
    ``*.<zone>`` wildcard certificate covers them.  The service part is
    therefore restricted to a single DNS label.
    """
    zone = str(zone or "").strip().strip(".").lower()
    prefix = str(prefix or "dr-").strip().lower()
    service = str(service or "").strip().lower()
    if not zone or "." not in zone:
        raise NPMError("shadow zone must be a fully qualified domain name")
    if not prefix or "." in prefix:
        raise NPMError("shadow prefix must be a single DNS label prefix")
    if not service or "." in service or not _SHADOW_LABEL_RE.match(service):
        raise NPMError(
            f"shadow service must be a single DNS label, got {service!r}"
        )
    first_label = f"{prefix}{service}"
    if len(first_label) > 63 or not _SHADOW_LABEL_RE.match(first_label):
        raise NPMError(f"invalid shadow hostname label: {first_label!r}")
    return f"{first_label}.{zone}"


def _certificate_table_exists(con: sqlite3.Connection) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='certificate'"
    ).fetchone()
    return row is not None


def _wildcard_certificate_id(con: sqlite3.Connection, zone: str) -> int:
    if not _certificate_table_exists(con):
        return 0
    wildcard = f"*.{zone.lower()}"
    rows = con.execute(
        "SELECT id, domain_names FROM certificate WHERE is_deleted = 0"
    ).fetchall()
    for row in rows:
        names = [item.lower() for item in _decode_domains(row["domain_names"])]
        if wildcard in names:
            return int(row["id"])
    return 0


def _active_proxy_rows(con: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = con.execute(
        "SELECT * FROM proxy_host WHERE is_deleted = 0 ORDER BY id"
    ).fetchall()
    return [dict(row) for row in rows]


def _shadow_plan(
    con: sqlite3.Connection,
    *,
    zone: str,
    prefix: str,
    hosts: list[dict[str, Any]] | None,
    exclude_domains: list[str] | None,
    certificate_id: int | None,
) -> list[dict[str, Any]]:
    zone = str(zone or "").strip().strip(".").lower()
    prefix = str(prefix or "dr-").strip().lower()
    rows = _active_proxy_rows(con)
    excluded = {
        str(item).strip().lower() for item in (exclude_domains or []) if item
    }
    mappings = [item for item in (hosts or []) if isinstance(item, dict)]
    if not mappings:
        # Auto mode: derive dr-<first-label>.<zone> from every non-apex host.
        for row in rows:
            for domain in _decode_domains(row.get("domain_names")):
                domain = domain.lower()
                if not domain.endswith("." + zone) or domain in excluded:
                    continue
                label = domain[: -len(zone) - 1].split(".")[-1]
                if label.startswith(prefix) or label == f"*":
                    continue
                mappings.append({"name": label, "source": domain})
    chosen_certificate = (
        int(certificate_id)
        if certificate_id is not None and int(certificate_id) > 0
        else _wildcard_certificate_id(con, zone)
    )
    planned: list[dict[str, Any]] = []
    seen_hosts: set[str] = set()
    for mapping in mappings:
        name = str(mapping.get("name") or "").strip().lower()
        source_domain = str(
            mapping.get("source")
            or mapping.get("source_domain")
            or (f"{name}.{zone}" if name else "")
        ).strip().lower().rstrip(".")
        if not source_domain:
            raise NPMError("shadow host mapping requires name and source domain")
        hostname = shadow_hostname(name, zone, prefix)
        configured_hostname = str(mapping.get("hostname") or "").strip().lower()
        if configured_hostname and configured_hostname != hostname:
            raise NPMError(
                f"shadow hostname {configured_hostname!r} does not match "
                f"single-prefix pattern {hostname!r}"
            )
        if hostname in source_domain or hostname == source_domain:
            raise NPMError("shadow hostname must differ from its source host")
        if hostname in seen_hosts:
            raise NPMError(f"duplicate shadow hostname: {hostname}")
        seen_hosts.add(hostname)
        matches = [
            row
            for row in rows
            if source_domain in [d.lower() for d in _decode_domains(row["domain_names"])]
        ]
        if len(matches) != 1:
            raise NPMError(
                f"expected exactly one active NPM proxy host for "
                f"{source_domain}, found {len(matches)}"
            )
        source_row = matches[0]
        cert_id = chosen_certificate
        if mapping.get("certificate_id") is not None:
            cert_id = int(mapping.get("certificate_id") or 0)
        planned.append(
            {
                "name": name,
                "source_domain": source_domain,
                "hostname": hostname,
                "source_proxy_host_id": int(source_row["id"]),
                "source_row": source_row,
                "access_list_id": int(source_row.get("access_list_id") or 0),
                "certificate_id": cert_id,
                "forward_scheme": source_row.get("forward_scheme"),
                "forward_host": source_row.get("forward_host"),
                "forward_port": source_row.get("forward_port"),
            }
        )
    return planned


def plan_shadow_proxy_hosts(
    db_path: str,
    *,
    zone: str,
    prefix: str = "dr-",
    hosts: list[dict[str, Any]] | None = None,
    exclude_domains: list[str] | None = None,
    certificate_id: int | None = None,
) -> dict[str, Any]:
    if not Path(db_path).exists():
        raise NPMError(f"NPM database not found: {db_path}")
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        planned = _shadow_plan(
            con,
            zone=zone,
            prefix=prefix,
            hosts=hosts,
            exclude_domains=exclude_domains,
            certificate_id=certificate_id,
        )
    finally:
        con.close()
    public = [
        {key: value for key, value in item.items() if key != "source_row"}
        for item in planned
    ]
    return {"hosts": public}


def apply_shadow_proxy_hosts(
    db_path: str,
    *,
    zone: str,
    prefix: str = "dr-",
    hosts: list[dict[str, Any]] | None = None,
    exclude_domains: list[str] | None = None,
    certificate_id: int | None = None,
) -> dict[str, Any]:
    """Create or refresh shadow proxy hosts, preserving NPM access lists.

    The target NPM database already has the real proxy hosts with their
    access lists (for example a Tailscale-only policy).  Each shadow alias is
    cloned from its source host so ``access_list_id`` and upstream settings
    stay identical; only the hostname and certificate selection change.
    """
    if not Path(db_path).exists():
        raise NPMError(f"NPM database not found: {db_path}")
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    created: list[str] = []
    updated: list[str] = []
    try:
        planned = _shadow_plan(
            con,
            zone=zone,
            prefix=prefix,
            hosts=hosts,
            exclude_domains=exclude_domains,
            certificate_id=certificate_id,
        )
        existing_rows = _active_proxy_rows(con)
        now = _now()
        for item in planned:
            source = item["source_row"]
            hostname = item["hostname"]
            cert_id = int(item["certificate_id"] or 0)
            values = {
                key: value
                for key, value in source.items()
                if key
                not in {
                    "id",
                    "created_on",
                    "modified_on",
                    "is_deleted",
                    "domain_names",
                    "certificate_id",
                    "ssl_forced",
                    "hsts_enabled",
                    "hsts_subdomains",
                }
            }
            values["modified_on"] = now
            values["is_deleted"] = 0
            values["domain_names"] = json.dumps([hostname])
            values["certificate_id"] = cert_id
            values["ssl_forced"] = int(source.get("ssl_forced") or 0) if cert_id else 0
            values["hsts_enabled"] = (
                int(source.get("hsts_enabled") or 0) if cert_id else 0
            )
            values["hsts_subdomains"] = (
                int(source.get("hsts_subdomains") or 0) if cert_id else 0
            )
            alias_rows = [
                row
                for row in existing_rows
                if hostname in [d.lower() for d in _decode_domains(row["domain_names"])]
            ]
            if alias_rows:
                alias_id = int(alias_rows[0]["id"])
                assignments = ", ".join(f"{key} = ?" for key in values)
                con.execute(
                    f"UPDATE proxy_host SET {assignments} WHERE id = ?",
                    [*values.values(), alias_id],
                )
                updated.append(hostname)
            else:
                values["created_on"] = now
                columns = ", ".join(values)
                placeholders = ", ".join("?" for _ in values)
                con.execute(
                    f"INSERT INTO proxy_host({columns}) VALUES({placeholders})",
                    list(values.values()),
                )
                created.append(hostname)
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return {
        "hosts": [
            {
                "name": item["name"],
                "source_domain": item["source_domain"],
                "hostname": item["hostname"],
                "access_list_id": item["access_list_id"],
                "certificate_id": item["certificate_id"],
                "forward_scheme": item["forward_scheme"],
                "forward_host": item["forward_host"],
                "forward_port": item["forward_port"],
            }
            for item in planned
        ],
        "created": created,
        "updated": updated,
    }


def verify_shadow_proxy_hosts(
    db_path: str,
    hostnames: list[str],
) -> dict[str, Any]:
    if not Path(db_path).exists():
        raise NPMError(f"NPM database not found: {db_path}")
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        rows = _active_proxy_rows(con)
    finally:
        con.close()
    by_host: dict[str, dict[str, Any]] = {}
    for row in rows:
        for domain in _decode_domains(row["domain_names"]):
            by_host[domain.lower()] = row
    missing = [host for host in hostnames if host.lower() not in by_host]
    if missing:
        raise NPMError("missing shadow NPM proxy host(s): " + ", ".join(missing))
    return {
        "hosts": hostnames,
        "access_lists": {
            host: int(by_host[host.lower()].get("access_list_id") or 0)
            for host in hostnames
        },
    }


def remove_shadow_proxy_hosts(
    db_path: str,
    hostnames: list[str],
) -> dict[str, Any]:
    """Remove only the requested shadow aliases from the NPM database."""
    if not Path(db_path).exists():
        raise NPMError(f"NPM database not found: {db_path}")
    targets = {str(host).strip().lower() for host in hostnames if host}
    if not targets:
        return {"removed": [], "updated": []}
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    removed: list[str] = []
    updated: list[str] = []
    try:
        now = _now()
        for row in _active_proxy_rows(con):
            domains = _decode_domains(row["domain_names"])
            matched = [domain for domain in domains if domain.lower() in targets]
            if not matched:
                continue
            remaining = [domain for domain in domains if domain.lower() not in targets]
            removed.extend(matched)
            if remaining:
                con.execute(
                    "UPDATE proxy_host SET domain_names = ?, modified_on = ? WHERE id = ?",
                    (json.dumps(remaining), now, int(row["id"])),
                )
                updated.append(str(row["id"]))
            else:
                con.execute(
                    "UPDATE proxy_host SET is_deleted = 1, modified_on = ? WHERE id = ?",
                    (now, int(row["id"])),
                )
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return {"removed": sorted(set(removed)), "updated": updated}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="npm-dr-policy")
    parser.add_argument(
        "--db",
        default="/var/lib/docker/volumes/npm_data/_data/database.sqlite",
    )
    parser.add_argument("--policies-json", default="[]")
    parser.add_argument("--required-hosts-json", default="[]")
    parser.add_argument(
        "--shadow-action",
        default="",
        choices=["", "plan", "apply", "verify", "remove"],
    )
    parser.add_argument("--shadow-zone", default="")
    parser.add_argument("--shadow-prefix", default="dr-")
    parser.add_argument("--shadow-hosts-json", default="[]")
    parser.add_argument("--shadow-hostnames-json", default="[]")
    parser.add_argument("--shadow-exclude-domains-json", default="[]")
    parser.add_argument("--shadow-certificate-id", type=int, default=None)
    args = parser.parse_args(argv)
    if not Path(args.db).exists():
        raise SystemExit(f"NPM database not found: {args.db}")
    if args.shadow_action:
        hosts = json.loads(args.shadow_hosts_json or "[]")
        hostnames = json.loads(args.shadow_hostnames_json or "[]")
        excluded = json.loads(args.shadow_exclude_domains_json or "[]")
        if args.shadow_action == "plan":
            result = plan_shadow_proxy_hosts(
                args.db,
                zone=args.shadow_zone,
                prefix=args.shadow_prefix,
                hosts=hosts,
                exclude_domains=excluded,
                certificate_id=args.shadow_certificate_id,
            )
        elif args.shadow_action == "apply":
            result = apply_shadow_proxy_hosts(
                args.db,
                zone=args.shadow_zone,
                prefix=args.shadow_prefix,
                hosts=hosts,
                exclude_domains=excluded,
                certificate_id=args.shadow_certificate_id,
            )
        elif args.shadow_action == "verify":
            if not hostnames:
                hostnames = [
                    str(item.get("hostname"))
                    for item in hosts
                    if isinstance(item, dict) and item.get("hostname")
                ]
            result = verify_shadow_proxy_hosts(args.db, hostnames)
        else:
            if not hostnames:
                hostnames = [
                    str(item.get("hostname"))
                    for item in hosts
                    if isinstance(item, dict) and item.get("hostname")
                ]
            result = remove_shadow_proxy_hosts(args.db, hostnames)
        print(json.dumps(result, sort_keys=True))
        return 0
    policies = json.loads(args.policies_json or "[]")
    required = json.loads(args.required_hosts_json or "[]")
    result = enforce_access_lists(args.db, policies)
    result.update(verify_proxy_hosts(args.db, required))
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
