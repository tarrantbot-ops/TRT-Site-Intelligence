"""Run the local development portal with explicit, literal configuration."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def read_environment(path: Path) -> dict[str, str]:
    """KEY=value only; quotes are stripped, never shell-expanded or executed."""
    output = {}
    for number, line in enumerate(path.read_text().splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError(f"Invalid configuration key on line {number}")
        if value.startswith(("'", '"')):
            if len(value) < 2 or value[-1] != value[0]:
                raise ValueError(f"Unclosed quoted value on line {number}")
            value = value[1:-1]
        output[key] = value
    return output


def prepare_environment(config, data_root=None):
    env = {"TRT_SITE_INTELLIGENCE_ENABLED": "0", "SITE_PORTAL_SECURE_COOKIE": "false",
           "SITE_PORTAL_DATA_ROOT": str(ROOT / ".local-data"),
           "OPENAI_USE_CODEX_OAUTH": "0", "OPENAI_USE_OPENCLAW_OAUTH": "0"}
    env.update(config)
    if data_root is not None:
        env["SITE_PORTAL_DATA_ROOT"] = str(Path(data_root).expanduser().resolve())
    return env


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, help="Optional literal KEY=value file; never loaded implicitly")
    parser.add_argument("--data-root", type=Path, help="Independent data directory (default: checkout/.local-data)")
    parser.add_argument("--port", type=int, default=8891, help="Loopback development port (default: 8891)")
    args = parser.parse_args(argv)
    if not 1024 <= args.port <= 65535:
        parser.error("Choose an unprivileged port between 1024 and 65535.")
    try:
        config = read_environment(args.env_file) if args.env_file else {}
    except (OSError, ValueError) as error:
        parser.error(str(error))
    env = prepare_environment(config, args.data_root)
    # Ignore ambient deployment settings. Import-time ASGI construction and any
    # optional provider see only the explicitly supplied app configuration.
    for key in tuple(os.environ):
        if key.startswith(("SITE_PORTAL_", "TRT_SITE_INTELLIGENCE_", "OPENAI_")) or key == "CODEX_ACCESS_TOKEN":
            os.environ.pop(key)
    os.environ.update(env)
    from app.main import app
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=args.port, forwarded_allow_ips="127.0.0.1")


if __name__ == "__main__":
    main()
