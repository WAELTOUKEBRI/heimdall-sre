"""Client for a local model served by Ollama.

One call per diagnosis, to /api/chat, with:
  - format: the Proposal JSON schema, narrowed to the incident (prompt.response_schema).
    Ollama turns it into a grammar, so the reply is always JSON of that shape (its
    content is checked afterwards, in validate.py);
  - think: false, temperature 0: a short, repeatable answer;
  - keep_alive: the model stays in GPU memory between incidents.
Nothing leaves the machine: the model runs on the host, reached through a relay.
"""

import time
from dataclasses import dataclass

import httpx
from pydantic import ValidationError

from heimdall.diagnosis.models import Proposal

# Ollama fills the context silently and drops the start of the prompt when it is
# full. A prompt that comes this close to the limit is treated as truncated.
CONTEXT_MARGIN_TOKENS = 256


class LLMError(Exception):
    """The model could not be reached, or its answer could not be read."""


@dataclass
class LLMAnswer:
    proposal: Proposal
    model: str
    duration_seconds: float
    prompt_tokens: int | None
    output_tokens: int | None


class OllamaClient:
    def __init__(
        self,
        client: httpx.AsyncClient,
        model: str,
        num_ctx: int = 8192,
        keep_alive: str = "30m",
    ):
        self._client = client
        self.model = model
        self.num_ctx = num_ctx
        self.keep_alive = keep_alive

    @property
    def url(self) -> str:
        return str(self._client.base_url)

    def request_body(self, messages: list[dict], schema: dict | None = None) -> dict:
        return {
            "model": self.model,
            "messages": messages,
            "format": schema or Proposal.model_json_schema(),
            "stream": False,
            "think": False,
            "keep_alive": self.keep_alive,
            "options": {"temperature": 0, "num_ctx": self.num_ctx},
        }

    async def propose(self, messages: list[dict], schema: dict | None = None) -> LLMAnswer:
        started = time.monotonic()
        try:
            response = await self._client.post("/api/chat", json=self.request_body(messages, schema))
        except httpx.TimeoutException as err:
            raise LLMError(f"no answer within {self._client.timeout.read:.0f}s") from err
        except httpx.HTTPError as err:
            raise LLMError(f"{type(err).__name__} calling {self.url}") from err
        if response.status_code != 200:
            raise LLMError(f"HTTP {response.status_code}: {_error_text(response)}")
        try:
            body = response.json()
            content = body["message"]["content"]
        except (ValueError, KeyError, TypeError) as err:
            raise LLMError("unexpected reply from Ollama") from err

        prompt_tokens = body.get("prompt_eval_count")
        if prompt_tokens and prompt_tokens >= self.num_ctx - CONTEXT_MARGIN_TOKENS:
            raise LLMError(f"prompt filled the context window ({prompt_tokens}/{self.num_ctx} tokens)")
        try:
            proposal = Proposal.model_validate_json(content)
        except ValidationError as err:
            raise LLMError(f"answer does not match the schema ({err.error_count()} error(s))") from err
        return LLMAnswer(
            proposal=proposal,
            model=body.get("model", self.model),
            duration_seconds=round(time.monotonic() - started, 2),
            prompt_tokens=prompt_tokens,
            output_tokens=body.get("eval_count"),
        )

    async def status(self) -> dict:
        """Is Ollama reachable, and is the model pulled? For /api/v1/llm and make verify."""
        status = {
            "enabled": True,
            "url": self.url,
            "model": self.model,
            "reachable": False,
            "model_present": False,
        }
        try:
            response = await self._client.get("/api/tags", timeout=5)
            response.raise_for_status()
            names = {m.get("name") for m in response.json().get("models", [])}
        except (httpx.HTTPError, ValueError, AttributeError) as err:
            return {**status, "error": f"{type(err).__name__} calling {self.url}"}
        status["reachable"] = True
        status["model_present"] = self.model in names or f"{self.model}:latest" in names
        if not status["model_present"]:
            status["error"] = f"model {self.model} is not pulled: run 'ollama pull {self.model}' on the host"
        return status


def _error_text(response: httpx.Response) -> str:
    try:
        return str(response.json().get("error", ""))[:200] or response.reason_phrase
    except ValueError:
        return response.text[:200] or response.reason_phrase
