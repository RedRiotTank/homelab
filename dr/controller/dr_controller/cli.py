"""`drctl` command line: image export/load and Phase 2 staging."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

from .cutover import CutoverManager
from .images import export_images, load_images
from .shadow import ShadowManager
from .stage import StageManager


def _json(data: object) -> None:
    print(json.dumps(data, indent=2, sort_keys=True, default=str))


def _cmd_images(args: argparse.Namespace) -> int:
    if args.images_command == "export":
        result = export_images(
            args.manifest,
            args.cache,
            profile=args.profile,
            dry_run=args.dry_run,
        )
    else:
        result = {
            "images": load_images(
                args.manifest,
                profile=args.profile,
                dry_run=args.dry_run,
            ),
            "dry_run": args.dry_run,
        }
    _json(result)
    return 0


def _cmd_stage(args: argparse.Namespace) -> int:
    repo_root = Path(__file__).resolve().parents[3]
    profile_path = args.profile_file or str(
        Path("/opt/dr/nodes") / f"{args.node}.yml"
    )
    manager = StageManager(
        node=args.node,
        profile=args.profile,
        target=args.target,
        repo=args.repo,
        profile_path=profile_path,
        keep=args.keep,
        cleanup=args.cleanup,
        dry_run=args.dry_run,
        report_dir=args.report_dir,
        repo_dir=str(args.repo_dir or repo_root),
    )
    result = manager.run()
    _json(result.__dict__)
    return 0


def _cmd_cutover(args: argparse.Namespace) -> int:
    profile_path = args.profile_file or str(
        Path("/opt/dr/nodes") / f"{args.node}.yml"
    )
    drill_id = args.drill_id or (
        "manual-" + args.kind + "-" + str(int(time.time()))
    )
    manager = CutoverManager(
        kind=args.kind,
        node=args.node,
        profile=args.profile,
        target=args.target,
        drill_id=drill_id,
        profile_path=profile_path,
        report_dir=args.report_dir,
        dry_run=args.dry_run,
        mode=args.mode,
    )
    result = manager.run()
    _json(result.__dict__)
    return 0


def _cmd_shadow(args: argparse.Namespace) -> int:
    profile_path = args.profile_file or str(
        Path("/opt/dr/nodes") / f"{args.node}.yml"
    )
    manager = ShadowManager(
        kind=args.kind,
        node=args.node,
        profile=args.profile,
        target=args.target,
        drill_id=args.drill_id or (
            "manual-" + args.kind + "-" + str(int(time.time()))
        ),
        profile_path=profile_path,
        report_dir=args.report_dir,
        dry_run=args.dry_run,
    )
    result = manager.run()
    _json(result.__dict__)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="drctl")
    parser.add_argument("--debug", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    images = sub.add_parser("images", help="Export/load local Docker images")
    images_sub = images.add_subparsers(dest="images_command", required=True)
    for name in ("export", "load"):
        p = images_sub.add_parser(name)
        p.add_argument(
            "--manifest", default="/opt/dr/images/manifest.yml"
        )
        p.add_argument("--cache", default="/opt/dr/images/cache")
        p.add_argument("--profile", default="drill-core")
        p.add_argument("--dry-run", action="store_true")
        p.set_defaults(func=_cmd_images)

    stage = sub.add_parser("stage", help="Restore a node into an isolated VM")
    stage.add_argument("--node", required=True)
    stage.add_argument("--profile", default="drill-core")
    stage.add_argument("--target", default="crimson-kvm")
    stage.add_argument("--repo", default="remote-primary")
    stage.add_argument("--profile-file", default="")
    stage.add_argument("--report-dir", default="/opt/dr/reports")
    stage.add_argument("--repo-dir", default="")
    stage.add_argument("--keep", action="store_true")
    stage.add_argument("--cleanup", action="store_true")
    stage.add_argument("--dry-run", action="store_true")
    stage.set_defaults(func=_cmd_stage)

    for kind in ("cutover", "rollback", "start-source", "verify-ingress", "recover"):
        command = sub.add_parser(kind, help=f"Phase 3 {kind} plan/execution")
        command.add_argument("--node", required=True)
        command.add_argument("--profile", default="drill-core")
        command.add_argument("--target", default="crimson-kvm")
        command.add_argument("--drill-id", default="")
        command.add_argument("--profile-file", default="")
        command.add_argument("--report-dir", default="/opt/dr/reports")
        command.add_argument("--mode", default="drill", choices=["drill", "recover"])
        command.add_argument("--dry-run", action="store_true")
        command.set_defaults(
            func=_cmd_cutover, kind=kind.replace("-", "_")
        )
    for kind in ("shadow-start", "shadow-cleanup"):
        command = sub.add_parser(kind, help=f"Shadow DR {kind}")
        command.add_argument("--node", required=True)
        command.add_argument("--profile", default="drill-core")
        command.add_argument("--target", default="crimson-kvm")
        command.add_argument("--drill-id", default="")
        command.add_argument("--profile-file", default="")
        command.add_argument("--report-dir", default="/opt/dr/reports")
        command.add_argument("--mode", default="shadow")
        command.add_argument("--dry-run", action="store_true")
        command.set_defaults(
            func=_cmd_shadow, kind=kind.replace("-", "_")
        )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
