import argparse
import asyncio
import json
import os
import sys
from datetime import UTC, datetime

import httpx
from dotenv import load_dotenv

from .core import TYPES, Request, generate
from .feeds import search
from .llm import Gateway


async def main():
    load_dotenv(".env")
    p = argparse.ArgumentParser()
    p.add_argument("topic")
    p.add_argument("--type", dest="post_type", choices=TYPES, default="новость")
    p.add_argument(
        "--position", default="", help="Позиция автора для мнения и контраргумента"
    )
    p.add_argument("--hours", type=int, default=36)
    p.add_argument("--sources", action="store_true")
    for key in ("style", "language", "audience"):
        p.add_argument("--" + key, default=argparse.SUPPRESS)
    args = vars(p.parse_args())
    only = args.pop("sources")
    try:
        req = Request(**args)
        if not only and req.needs_position:
            p.error("Для этого жанра укажи свою позицию через --position.")
        async with httpx.AsyncClient(
            proxy=os.getenv("PROXY_URL") or None, timeout=50
        ) as client:
            if only:
                items = await search(client, req, datetime.now(UTC))
                print(
                    json.dumps(
                        [s.model_dump(mode="json") for s in items],
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return
            model = Gateway.from_env(client)
            result = await generate(req, client, model)
            print(result.model_dump_json(indent=2))
            print("Токены по данным API", model.tokens, file=sys.stderr)
            if result.status == "error":
                raise SystemExit(1)
    except RuntimeError as exc:
        p.error(str(exc))
    except (ValueError, httpx.HTTPError):
        p.error("Проверьте тему, интервал (1–168 ч) и прокси")


if __name__ == "__main__":
    asyncio.run(main())
