from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
from dotenv import load_dotenv


class AzureOpenAIClient:
    """Small Microsoft Foundry project client using the OpenAI v1 API."""

    def __init__(
        self,
        endpoint: str,
        api_key: str,
        chat_deployment: str = "",
        embedding_deployment: str = "",
        timeout_seconds: float = 60.0,
    ) -> None:
        parsed = urlsplit(endpoint.strip())
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("AZURE_OPENAI_ENDPOINT must be an absolute HTTPS API URL")
        path = parsed.path.rstrip("/")
        if path.endswith(("/responses", "/embeddings")):
            path = path.rsplit("/", 1)[0]
        if not path.endswith("/openai/v1"):
            path = f"{path}/openai/v1"
        self.api_base = urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))
        self.resource_base = urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
        self.api_key = api_key
        self.chat_deployment = chat_deployment
        self.embedding_deployment = embedding_deployment
        self.timeout_seconds = timeout_seconds

    @classmethod
    def from_environment(cls) -> AzureOpenAIClient | None:
        project_root = Path(__file__).resolve().parent.parent
        load_dotenv(
            dotenv_path=project_root / ".env",
            override=False,
        )
        load_dotenv(
            dotenv_path=project_root / "secrets.env",
            override=False,
        )
        if os.getenv("LLM_MODE", "auto").strip().casefold() in {"disabled", "off", "mock"}:
            return None
        endpoint = os.getenv("AZURE_OPENAI_ENDPOINT", "").strip()
        api_key = os.getenv("AZURE_OPENAI_API_KEY", "").strip()
        if bool(endpoint) != bool(api_key):
            raise ValueError(
                "AZURE_OPENAI_ENDPOINT and AZURE_OPENAI_API_KEY must be configured together"
            )
        if not endpoint or not api_key:
            return None
        return cls(
            endpoint=endpoint,
            api_key=api_key,
            chat_deployment=os.getenv("AZURE_OPENAI_CHAT_DEPLOYMENT", "").strip(),
            embedding_deployment=os.getenv(
                "AZURE_OPENAI_EMBEDDING_DEPLOYMENT", ""
            ).strip(),
        )

    def create_response(
        self,
        input_messages: list[dict[str, Any]],
        *,
        text_format: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self.chat_deployment != "gpt-4.1-mini":
            raise ValueError(
                "AZURE_OPENAI_CHAT_DEPLOYMENT must be gpt-4.1-mini"
            )
        body: dict[str, Any] = {
            "model": self.chat_deployment,
            "input": input_messages,
        }
        if text_format is not None:
            body["text"] = {"format": text_format}
        with httpx.Client(timeout=self.timeout_seconds) as client:
            response = client.post(
                f"{self.api_base}/responses",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json=body,
            )
            response.raise_for_status()
            data = response.json()
        if not isinstance(data, dict):
            raise ValueError("Foundry response was not a JSON object")
        return data

    def embed(self, texts: list[str]) -> list[list[float]]:
        if self.embedding_deployment != "text-embedding-3-small":
            raise ValueError(
                "AZURE_OPENAI_EMBEDDING_DEPLOYMENT must be text-embedding-3-small"
            )
        if not texts:
            return []
        with httpx.Client(timeout=self.timeout_seconds) as client:
            response = client.post(
                f"{self.resource_base}/openai/deployments/"
                f"{self.embedding_deployment}/embeddings",
                params={"api-version": "2024-02-01"},
                headers={"api-key": self.api_key},
                json={"input": texts},
            )
            response.raise_for_status()
            data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            raise ValueError("Foundry embeddings response was invalid")
        indexed: list[tuple[int, list[float]]] = []
        for item in data["data"]:
            if not isinstance(item, dict) or not isinstance(item.get("embedding"), list):
                raise ValueError("Foundry embeddings response was invalid")
            index = item.get("index")
            embedding = item["embedding"]
            if not isinstance(index, int) or any(
                not isinstance(value, (int, float)) for value in embedding
            ):
                raise ValueError("Foundry embeddings response was invalid")
            indexed.append((index, [float(value) for value in embedding]))
        indexed.sort(key=lambda pair: pair[0])
        if len(indexed) != len(texts):
            raise ValueError("Foundry returned an incomplete embeddings response")
        return [vector for _index, vector in indexed]


def response_text(response: dict[str, Any]) -> str:
    """Read text blocks from the Responses API without exposing request contents."""
    output = response.get("output")
    if not isinstance(output, list):
        raise ValueError("Foundry response did not contain output")
    parts = [
        item.get("text", "")
        for message in output
        if isinstance(message, dict) and isinstance(message.get("content"), list)
        for item in message["content"]
        if isinstance(item, dict) and item.get("type") == "output_text"
    ]
    text = "".join(part for part in parts if isinstance(part, str))
    if not text:
        raise ValueError("Foundry response contained no output text")
    return text
