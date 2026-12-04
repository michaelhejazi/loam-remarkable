#!/usr/bin/env python3
"""Subprocess entry point wrapping the Python `typst` package.

Running Typst in a child process lets the caller place it inside a transient
systemd user scope (`MemoryMax=...`) so an out-of-memory kill on a very large
EPUB only ends this worker and never affects the plugin HTTP server.
"""
from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    try:
        import typst  # type: ignore
    except ImportError as exc:
        sys.stderr.write(f"Python typst package is not installed: {exc}\n")
        return 127

    ap = argparse.ArgumentParser(prog="typst_worker")
    ap.add_argument("--version", action="store_true")
    sub = ap.add_subparsers(dest="cmd")

    p_c = sub.add_parser("compile")
    p_c.add_argument("--format", default="pdf")
    p_c.add_argument("--root", default=None)
    p_c.add_argument("input")
    p_c.add_argument("output")

    p_q = sub.add_parser("query")
    p_q.add_argument("--root", default=None)
    p_q.add_argument("--field", default=None)
    p_q.add_argument("input")
    p_q.add_argument("selector")

    args = ap.parse_args(argv)
    if args.version:
        print(f"typst {getattr(typst, '__version__', 'unknown')} (python)")
        return 0
    if args.cmd == "compile":
        typst.compile(
            args.input,
            output=args.output,
            root=args.root,
            format=args.format,
        )
        return 0
    if args.cmd == "query":
        out = typst.query(
            args.input,
            args.selector,
            field=args.field,
            format="json",
            root=args.root,
        )
        if isinstance(out, bytes):
            sys.stdout.write(out.decode("utf-8"))
        else:
            sys.stdout.write(str(out))
        return 0
    ap.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
