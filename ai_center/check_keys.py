import asyncio
import json

from config import settings
from llm_router import LLMRouter


async def main() -> int:
    router = LLMRouter(settings)
    statuses = await router.check_all()
    print(json.dumps(statuses, ensure_ascii=False, indent=2))
    return 0 if all(item["status"] == "OK" for item in statuses.values()) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
