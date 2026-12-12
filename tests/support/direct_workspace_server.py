"""Disposable localhost API for anonymous browser workspace acceptance."""
from __future__ import annotations

import argparse
import secrets
from pathlib import Path

import uvicorn

from forgeflow.api.app import create_app
from forgeflow.api.settings import create_settings
from forgeflow.product import FakeProductExecutor


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--mode", choices=("local", "local_operator", "hosted"), required=True)
    args = parser.parse_args()
    env = {
        "FORGEFLOW_DATA_ROOT": str(args.root / "runs"),
        "FORGEFLOW_APPROVALS_ROOT": str(args.root / "state"),
        "FORGEFLOW_SESSION_SECRET": secrets.token_hex(32),
        "FORGEFLOW_DEPLOYMENT": "hosted" if args.mode == "hosted" else "local",
        "FORGEFLOW_SECURE_COOKIE": "true" if args.mode == "hosted" else "false",
    }
    if args.mode == "local_operator":
        env["FORGEFLOW_LOCAL_OPERATOR_PRINCIPAL"] = secrets.token_hex(13)
    elif args.mode == "hosted":
        env["FORGEFLOW_TRUSTED_HOSTS"] = "127.0.0.1"
        env["FORGEFLOW_ENVIRONMENT_GENERATION"] = secrets.token_hex(16)
    app = create_app(create_settings(env), product_executor=FakeProductExecutor())
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="error", access_log=False)


if __name__ == "__main__":
    main()
