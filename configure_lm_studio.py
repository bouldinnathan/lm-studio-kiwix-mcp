#!/usr/bin/env python3
"""Install or update the Kiwix MCP entry in LM Studio's mcp.json."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any

from kiwix_mcp import KiwixError, normalize_base_url, parse_port


DEFAULT_SERVER_NAME = "kiwix"


def default_config_path() -> Path:
    lmstudio_home = os.environ.get("LMSTUDIO_HOME")
    return Path(lmstudio_home).expanduser() / "mcp.json" if lmstudio_home else Path.home() / ".lmstudio" / "mcp.json"


def load_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"mcpServers": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError(f"mcpServers in {path} must be a JSON object")
    return data


def server_entry(
    bridge_path: Path,
    *,
    python_path: Path,
    host: str,
    port: int,
    language: str,
    base_url: str | None = None,
) -> dict[str, Any]:
    environment = {"KIWIX_DEFAULT_LANGUAGE": language}
    if base_url:
        environment["KIWIX_BASE_URL"] = base_url
    else:
        environment.update({"KIWIX_HOST": host, "KIWIX_PORT": str(port)})
    return {
        "command": str(python_path),
        "args": [str(bridge_path)],
        "env": environment,
    }


def write_config(path: Path, data: dict[str, Any]) -> Path | None:
    path.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    if path.exists():
        timestamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup = path.with_name(f"{path.name}.backup-{timestamp}")
        shutil.copy2(path, backup)
        mode = path.stat().st_mode & 0o777
    else:
        mode = 0o600

    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()
    return backup


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=parse_port, default=8080, help="Kiwix HTTP port (default: 8080).")
    parser.add_argument("--host", default="127.0.0.1", help="Kiwix host (default: 127.0.0.1).")
    parser.add_argument("--base-url", help="Optional full Kiwix root URL; overrides --host and --port.")
    parser.add_argument("--language", default="eng", help="Default ISO 639-3 search language (default: eng).")
    parser.add_argument("--name", default=DEFAULT_SERVER_NAME, help=f"LM Studio MCP name (default: {DEFAULT_SERVER_NAME}).")
    parser.add_argument("--config", type=Path, default=default_config_path(), help="Path to LM Studio mcp.json.")
    parser.add_argument("--python", type=Path, default=Path(sys.executable).resolve(), help="Python executable LM Studio should run.")
    parser.add_argument("--dry-run", action="store_true", help="Print only the proposed Kiwix entry without writing.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    bridge_path = Path(__file__).resolve().with_name("kiwix_mcp.py")
    if not bridge_path.is_file():
        print(f"Bridge not found: {bridge_path}", file=sys.stderr)
        return 2
    if not args.python.is_file():
        print(f"Python executable not found: {args.python}", file=sys.stderr)
        return 2

    try:
        base_url = normalize_base_url(args.base_url) if args.base_url else None
    except KiwixError as exc:
        print(f"Invalid Kiwix URL: {exc}", file=sys.stderr)
        return 2

    entry = server_entry(
        bridge_path,
        python_path=args.python.resolve(),
        host=args.host,
        port=args.port,
        language=args.language,
        base_url=base_url,
    )
    if args.dry_run:
        print(json.dumps({args.name: entry}, ensure_ascii=False, indent=2))
        return 0

    config_path = args.config.expanduser().resolve()
    try:
        config = load_config(config_path)
        existing = config["mcpServers"].get(args.name)
        if existing == entry:
            print(f"LM Studio is already configured for Kiwix at {config_path}")
            return 0
        config["mcpServers"][args.name] = entry
        backup = write_config(config_path, config)
    except (OSError, ValueError) as exc:
        print(f"Could not update LM Studio configuration: {exc}", file=sys.stderr)
        return 1

    print(f"Configured LM Studio MCP server '{args.name}' in {config_path}")
    if base_url:
        print(f"Kiwix endpoint: {base_url}")
    else:
        print(f"Kiwix endpoint: http://{args.host}:{args.port}")
    if backup:
        print(f"Previous configuration backed up to {backup}")
    print("Restart LM Studio if the Kiwix tools do not appear immediately.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
