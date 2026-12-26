from __future__ import annotations

import sys

import httpx

from copilot.foundry import AzureOpenAIClient


def main() -> int:
    client = AzureOpenAIClient.from_environment()
    if client is None:
        print("Foundry configuration missing: set endpoint and API key in secrets.env.")
        return 2

    failures = 0
    try:
        client.create_response(
            [{"role": "user", "content": "Reply with exactly OK."}]
        )
        print(f"gpt-4.1-mini: connected ({client.chat_deployment})")
    except httpx.HTTPStatusError as exc:
        failures += 1
        print(f"gpt-4.1-mini: HTTP {exc.response.status_code}")
    except (httpx.RequestError, ValueError) as exc:
        failures += 1
        print(f"gpt-4.1-mini: connection failed ({type(exc).__name__})")

    try:
        embeddings = client.embed(["ClaimLens Foundry connectivity check"])
        print(
            "text-embedding-3-small: connected "
            f"({client.embedding_deployment}, {len(embeddings[0])} dimensions)"
        )
    except httpx.HTTPStatusError as exc:
        failures += 1
        print(f"text-embedding-3-small: HTTP {exc.response.status_code}")
    except (httpx.RequestError, ValueError) as exc:
        failures += 1
        print(f"text-embedding-3-small: connection failed ({type(exc).__name__})")

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
