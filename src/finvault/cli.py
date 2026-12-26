"""Command-line entry point.

Plain text on stdout when it is a terminal, JSON when it is piped or captured
(``--json``/``--text`` choose); diagnostics always go to stderr.
"""

from __future__ import annotations

import argparse
import errno
import getpass
import json
import os
import sys
import time
import warnings
from collections.abc import Sequence
from datetime import datetime
from functools import partial

from finvault import __version__, render, vault
from finvault.config import DEFAULT_CONFIG, Config, load_config
from finvault.errors import EXIT_OK, FinvaultError
from finvault.errors import warn as _warn
from finvault.pathutil import is_under
from finvault.platform import MacPlatform


def _prompt(prompt: str, command: str) -> str:
    # getpass warns just before falling back to a possibly echoed read from stdin.
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt)
        except getpass.GetPassWarning:
            raise FinvaultError(
                "the passphrase must be typed at a terminal", f"run finvault {command} in a terminal window"
            ) from None


def ask_passphrase(command: str | None = None) -> str:
    """Read the vault passphrase from the terminal with no echo."""
    pw = _prompt("Vault passphrase: ", command or "unlock")
    if not pw:
        raise FinvaultError("no passphrase entered", "run the command again and type the passphrase")
    return pw


def ask_new_passphrase(command: str | None = None) -> str:
    """Read a new passphrase twice with no echo."""
    command = command or "init"
    pw = _prompt("New vault passphrase: ", command)
    if len(pw) < vault.MIN_PASSPHRASE_LEN:
        raise FinvaultError(
            f"the passphrase is shorter than {vault.MIN_PASSPHRASE_LEN} characters",
            "pick a longer one and keep it in your password manager",
        )
    if _prompt("Type it again: ", command) != pw:
        raise FinvaultError("the two passphrases differ", "run the command again")
    return pw


def default_deps(command: str | None = None) -> vault.Deps:
    return vault.Deps(
        platform=MacPlatform(),
        ask_passphrase=partial(ask_passphrase, command),
        ask_new_passphrase=partial(ask_new_passphrase, command),
        now=datetime.now,
        sleep=time.sleep,
        warn=_warn,
    )


def build_parser() -> argparse.ArgumentParser:
    config_help = f"vault config file (default {DEFAULT_CONFIG})"
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=argparse.SUPPRESS, help=config_help)
    _add_output_flags(common, dest="output", default=argparse.SUPPRESS)
    parser = _Parser(
        prog="finvault",
        description="Keep folders in encrypted APFS sparse bundles, unlocked at their own paths.",
    )
    parser.add_argument("--config", default=None, help=config_help)
    _add_output_flags(parser, dest="root_output", default=None)
    parser.add_argument("--version", action="version", version=f"finvault {__version__}")
    sub = parser.add_subparsers(
        dest="command", required=True, metavar="<command>", parser_class=argparse.ArgumentParser
    )
    p = sub.add_parser("init", parents=[common], help="create the encrypted image for a folder")
    p.add_argument("name")
    p = sub.add_parser("resize", parents=[common], help="change a closed image's size cap")
    p.add_argument("name")
    p.add_argument("size", help="new cap, such as 500m, 50g or 1t")
    p = sub.add_parser("migrate", parents=[common], help="copy a folder into its image (keeps <path>.plain)")
    p.add_argument("name")
    sub.add_parser("archive", parents=[common], help="build a read-only encrypted archive of the .plain folders")
    sub.add_parser("unlock", parents=[common], help="unlock every image at its folder's path")
    p = sub.add_parser("lock", parents=[common], help="sweep, close every image, set mountpoints to 000")
    p.add_argument("--force", action="store_true", help="end hc terminals working in the vault")
    p.add_argument("--skip-sweep", action="store_true", help="close the images without sweeping")
    sub.add_parser("status", parents=[common], help="show what is unlocked, busy and waiting to be swept")
    sub.add_parser("verify", parents=[common], help="check unlocked images against their checksum lists")
    p = sub.add_parser("sweep", parents=[common], help="move vault traces out of Claude Code's shared files")
    p.add_argument("--dry-run", action="store_true", help="only count what would move")
    sub.add_parser("restore-history", parents=[common], help="merge swept history lines back")
    return parser


class _Parser(argparse.ArgumentParser):
    """Rejects ``--json`` and ``--text`` given on opposite sides of the command."""

    def parse_args(self, args: Sequence[str] | None = None, namespace: None = None) -> argparse.Namespace:  # type: ignore[override]  # narrower than argparse's overloads
        parsed = super().parse_args(args, namespace)
        root, sub = getattr(parsed, "root_output", None), getattr(parsed, "output", None)
        if root and sub and root != sub:
            self.error("argument --json/--text: give only one of them")
        parsed.output = sub or root
        return parsed


def _add_output_flags(parser: argparse.ArgumentParser, *, dest: str, default: object) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--json", dest=dest, action="store_const", const="json", default=default,
        help="print JSON (the default when stdout is not a terminal)",
    )  # fmt: skip
    group.add_argument(
        "--text", dest=dest, action="store_const", const="text", default=default,
        help="print plain text (the default when stdout is a terminal)",
    )  # fmt: skip


def _emit(payload: dict[str, object], output: str | None) -> None:
    mode = output or ("text" if sys.stdout.isatty() else "json")
    if mode == "text":
        sys.stdout.write(render.render(payload, os.path.expanduser("~")))
    else:
        print(json.dumps(payload, indent=2, sort_keys=True))


def dispatch(args: argparse.Namespace, deps: vault.Deps, cfg: Config) -> vault.Outcome:
    match args.command:
        case "init":
            return vault.init(cfg, deps, args.name)
        case "resize":
            return vault.resize(cfg, deps, args.name, args.size)
        case "migrate":
            return vault.migrate(cfg, deps, args.name)
        case "archive":
            return vault.archive(cfg, deps)
        case "unlock":
            return vault.unlock(cfg, deps)
        case "lock":
            return vault.lock(cfg, deps, force=args.force, skip_sweep=args.skip_sweep)
        case "status":
            return vault.status(cfg, deps)
        case "verify":
            return vault.verify(cfg, deps)
        case "sweep":
            return vault.sweep(cfg, deps, dry_run=args.dry_run)
        case "restore-history":
            return vault.restore_history(cfg, deps)
        case _:
            raise FinvaultError(f"unknown command {args.command}", "run finvault --help")


def _filesystem_error(exc: OSError, command: str, cfg: Config | None) -> FinvaultError:
    filename = exc.filename or exc.filename2
    path = os.fsdecode(filename) if filename is not None else None
    if exc.errno == errno.ENOSPC:
        volume = f"the volume containing {path}" if path else "the affected volume"
        hint = f"free up disk space on {volume}"
        if cfg and command in ("lock", "sweep") and path:
            for folder in cfg.folders:
                if is_under(path, folder.path):
                    hint = (
                        f"the image for {folder.name} is full; lock, then run finvault resize {folder.name} "
                        "<bigger size>. If the sweep blocks lock, use finvault lock --skip-sweep, resize, "
                        "then unlock and lock again. If the host disk is full, free up disk space on it"
                    )
                    break
    elif exc.errno in (errno.EACCES, errno.EPERM):
        hint = f"fix the permissions on {path or 'the affected file or folder'}"
    else:
        hint = f"check {path or 'the affected file or folder'} and try again"
    if command in ("lock", "sweep", "restore-history"):
        hint += ". Since part of the work may have finished, run finvault status to see what's left"
    return FinvaultError(str(exc), hint, details={"path": path} if path else None)


def main(argv: list[str] | None = None, deps: vault.Deps | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = None
    try:
        cfg = load_config(args.config)
        outcome = dispatch(args, deps or default_deps(args.command), cfg)
    except (FinvaultError, OSError) as exc:
        error = _filesystem_error(exc, args.command, cfg) if isinstance(exc, OSError) else exc
        print(f"finvault: error: {render.clean(error.message)}", file=sys.stderr)
        if error.hint:
            print(f"finvault: what to do: {render.clean(error.hint)}", file=sys.stderr)
        payload = {"ok": False, "command": args.command, "error": error.message, "hint": error.hint, **error.details}
        _emit(payload, args.output)
        return error.exit_code
    payload = {"ok": outcome.exit_code == EXIT_OK, "command": args.command, **outcome.data}
    _emit(payload, args.output)
    return outcome.exit_code


if __name__ == "__main__":
    sys.exit(main())
