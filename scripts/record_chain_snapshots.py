"""Record consecutive live option-chain snapshots for the Chain Showboard replay.

Read-only: GET requests to the INDstocks option chain only. Two requests per
poll at most (expiry is looked up once), well under the 5 req/s data limit.

    python scripts/record_chain_snapshots.py --seconds 5 --minutes 10
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "api" / "src"))
sys.path.insert(0, str(ROOT / "apps" / "streamlit"))

from qn_ui.common import configure_environment  # noqa: E402

configure_environment()

from quantnifty.market_data import IndstocksClient, analytics  # noqa: E402


async def main(args: argparse.Namespace) -> None:
    client = IndstocksClient(os.getenv("INDSTOCKS_API_TOKEN") or os.getenv("INDSTOCKS_TOKEN") or "")
    expiry = os.getenv("NIFTY_EXPIRY") or await client.nearest_expiry()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + args.minutes * 60
    with out.open("a", encoding="utf-8") as fh:
        while time.time() < deadline:
            started = time.time()
            try:
                spot, rows = await client.option_chain(os.getenv("NIFTY_SECURITY_ID", "40000001"), expiry)
                snap = analytics(spot, rows, expiry)
                snap["expiry"] = expiry
                snap["timestamp"] = datetime.now(timezone.utc).isoformat()
                snap.pop("strike_selection", None)
                fh.write(json.dumps(snap, default=str) + "\n")
                fh.flush()
                print(snap["timestamp"], spot, flush=True)
            except Exception as exc:  # keep recording; report the gap
                print("error:", exc, flush=True)
            await asyncio.sleep(max(0.0, args.seconds - (time.time() - started)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=float, default=5.0)
    parser.add_argument("--minutes", type=float, default=10.0)
    parser.add_argument("--out", default=str(ROOT / ".quantnifty" / "showboard_replay.jsonl"))
    asyncio.run(main(parser.parse_args()))
