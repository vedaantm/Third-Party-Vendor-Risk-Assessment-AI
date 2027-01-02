"""
The LLM gateway's keys (ADR 0049): make gateway-key

1. LITELLM_MASTER_KEY, the gateway's admin key: made and written to
   backend/.env if it is missing. The litellm container reads it at start,
   so after a new one: docker compose up -d litellm, then run this again.
2. LLM_GATEWAY_KEY, the app's own key: made by the running gateway with a
   budget (GATEWAY_BUDGET_USD a day, default 2.00, at the providers' list
   prices; Groq's free tier costs nothing, so the budget is a ceiling on
   use, not a bill) and written to backend/.env. A key that still works
   is kept.

Neither key is printed.
"""

import argparse
import os
import secrets
import sys
from pathlib import Path

import httpx
from dotenv import dotenv_values

ENV = Path(
    os.environ.get("GATEWAY_ENV_FILE") or Path(__file__).resolve().parents[1] / ".env"
)
GATEWAY = os.environ.get("GATEWAY_URL", "http://127.0.0.1:4000")
MODELS = [
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "qwen/qwen3.8-27b",
    "local",
    "reasoning",
    "extraction",
]


def _write(name: str, value: str) -> None:
    """name=value in backend/.env: the line replaced, or added."""
    lines = ENV.read_text().splitlines() if ENV.exists() else []
    out, done = [], False
    for line in lines:
        if line.split("=", 1)[0].strip() == name:
            out.append(f"{name}={value}")
            done = True
        else:
            out.append(line)
    if not done:
        out.append(f"{name}={value}")
    ENV.write_text("\n".join(out) + "\n")


def _works(client: httpx.Client, key: str) -> bool:
    r = client.get("/key/info", headers={"Authorization": f"Bearer {key}"})
    return r.status_code == 200


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--budget",
        type=float,
        default=float(os.environ.get("GATEWAY_BUDGET_USD", "2.0")),
    )
    parser.add_argument(
        "--master-only",
        action="store_true",
        help="only make LITELLM_MASTER_KEY if missing (make up runs this)",
    )
    args = parser.parse_args(argv)

    env = dotenv_values(ENV) if ENV.exists() else {}
    master = (env.get("LITELLM_MASTER_KEY") or "").strip()
    if not master:
        _write("LITELLM_MASTER_KEY", f"sk-{secrets.token_urlsafe(32)}")
        print(f"Wrote a new LITELLM_MASTER_KEY to {ENV}.")
        if not args.master_only:
            print(
                "Start the gateway with it (docker compose up -d litellm), then run this again."
            )
        return 0
    if args.master_only:
        return 0

    with httpx.Client(base_url=GATEWAY, timeout=20) as client:
        try:
            client.get("/health/liveliness").raise_for_status()
        except httpx.HTTPError as e:
            print(
                f"The gateway at {GATEWAY} is not answering ({type(e).__name__}): "
                "docker compose up -d litellm",
                file=sys.stderr,
            )
            return 1
        current = (env.get("LLM_GATEWAY_KEY") or "").strip()
        if current and _works(client, current):
            print(f"LLM_GATEWAY_KEY in {ENV} works; kept.")
            return 0
        r = client.post(
            "/key/generate",
            headers={"Authorization": f"Bearer {master}"},
            json={
                "key_alias": f"vendoriq-app-{secrets.token_hex(3)}",
                "models": MODELS,
                "max_budget": args.budget,
                "budget_duration": "1d",
                "metadata": {"service": "vendoriq"},
            },
        )
        if r.status_code != 200:
            print(
                f"The gateway refused to make a key ({r.status_code}): {r.text[:300]}",
                file=sys.stderr,
            )
            return 1
        _write("LLM_GATEWAY_KEY", r.json()["key"])
    print(
        f"Wrote LLM_GATEWAY_KEY to {ENV} (budget ${args.budget:.2f} a day). "
        "Restart the backend and worker to use it."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
