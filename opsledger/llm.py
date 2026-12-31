"""Talks to the AI model. The only file that knows which service is used."""
import time
from dataclasses import dataclass, replace
from typing import Any, Protocol, cast

import openai

from opsledger.config import Settings

Message = dict[str, Any]
# Models often write special hyphens, spaces and brackets. A plain "[RF-1]" can be checked and printed everywhere.
PLAIN = str.maketrans({"\u2010": "-", "\u2011": "-", "\u00a0": " ", "\u202f": " ", "\u2009": " ",
                       "\u3010": " [", "\u3011": "]"})


class LLMUnavailable(Exception):
    """No model could answer. The message is for the developer, not for the customer."""


@dataclass(frozen=True)
class ModelReply:
    message: Message
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    waited: float = 0  # seconds spent waiting for the per-minute limit


class Model(Protocol):
    """Anything that can play the model. The tests use a scripted one."""
    def __call__(self, messages: list[Message], tools: list[dict[str, Any]]) -> ModelReply: ...


class LLM:
    """max_wait is how many seconds to wait when every model is at its limit for this minute."""

    def __init__(self, settings: Settings | None = None, max_wait: float = 8) -> None:
        settings = settings or Settings()
        if settings.groq_api_key is None:
            raise LLMUnavailable("GROQ_API_KEY is empty. Put your key in the .env file.")
        self.models = settings.models
        self.max_wait = max_wait
        self.client = openai.OpenAI(api_key=settings.groq_api_key.get_secret_value(),
                                    base_url=settings.llm_base_url, timeout=20, max_retries=0)

    def __call__(self, messages: list[Message], tools: list[dict[str, Any]]) -> ModelReply:
        """Moves to the next model when one fails or is at its limit."""
        started = time.monotonic()
        waited = 0.0
        while True:
            problems: list[str] = []
            waits: list[float] = []
            for model in self.models:
                try:
                    return replace(self.ask(model, messages, tools), waited=waited)
                except openai.AuthenticationError as error:
                    raise LLMUnavailable("The API key was refused. Check GROQ_API_KEY.") from error
                except openai.RateLimitError as error:
                    waits.append(retry_after(error))
                    problems.append(f"{model}: at its limit")
                except openai.OpenAIError as error:
                    problems.append(f"{model}: {type(error).__name__}: {str(error)[:200]}")
            if not waits or time.monotonic() + min(waits) > started + self.max_wait:
                raise LLMUnavailable(" | ".join(problems))
            time.sleep(min(waits))
            waited += min(waits)

    def ask(self, model: str, messages: list[Message], tools: list[dict[str, Any]]) -> ModelReply:
        extra: dict[str, Any] = {"reasoning_effort": "low"} if "gpt-oss" in model else {}
        if tools:
            extra["tools"] = tools
        r = self.client.chat.completions.create(
            model=model, messages=cast(Any, messages), temperature=0, max_completion_tokens=1500, **extra)
        message = r.choices[0].message
        calls = [{"id": c.id, "type": "function",
                  "function": {"name": c.function.name, "arguments": c.function.arguments}}
                 for c in message.tool_calls or [] if c.type == "function"]
        answer: Message = {"role": "assistant", "content": (message.content or "").translate(PLAIN)}
        if calls:
            answer["tool_calls"] = calls
        return ModelReply(answer, model, *((r.usage.prompt_tokens, r.usage.completion_tokens) if r.usage else (0, 0)))


def retry_after(error: openai.RateLimitError) -> float:
    try:
        return max(1.0, float(error.response.headers.get("retry-after", 5)))
    except ValueError:
        return 5.0


if __name__ == "__main__":  # Tests the key: python -m opsledger.llm
    try:
        answer = LLM()([{"role": "user", "content": "Reply with the word ready."}], [])
        print(f"The key works. {answer.model} answered: {answer.message['content']}")
    except LLMUnavailable as problem:
        raise SystemExit(f"The AI is not working: {problem}") from None
