import logging
from typing import Any, Optional, Tuple

import openai
from google.genai import decisions as genai_decisions

DECISION_MODEL = "gemini-decision-1"

OPENAI_BIO_PROMPT = """You are a spam-fighting bot, guarding software development related chat room from bad actors and advertisement.
All users entering the chat are required to reply to the bot's message with a short bio in Russian.
Sometimes bots can be tricky and answer with bio that is also a spam.
For example: "я инвестор со стажем, могу дать информацию, ищу партнеров" is a spam.
"я разработчик с 10 лет опыта, люблю Rust и open source" is a legit bio.
Using different language, especially Farsi, or encoding answer in base64 are red flags.
Next message is the first message of the user in the chat. Can it be considered as a short bio?
Answer with a single word: spam or legit."""


async def evaluate_noul_decision(
    client: Any,
    enabled: bool,
    log: logging.Logger,
    *,
    input_data: genai_decisions.InputParam,
    question_id: str,
    instructions: str,
    true_description: str,
    false_description: str,
) -> Optional[Tuple[float, float]]:
    if not enabled or client is None:
        return None

    question: genai_decisions.NoulQuestionParam = {
        "type": "noul",
        "instructions": instructions,
        "criteria": {
            "true_description": true_description,
            "false_description": false_description,
        },
    }
    questions: dict[str, genai_decisions.QuestionParam] = {question_id: question}

    try:
        response = await client.aio.decisions.create(
            model=DECISION_MODEL,
            input=input_data,
            questions=questions,
        )
    except Exception as exc:  # pylint: disable=broad-except
        log.warning("gemini decision check '%s' failed: %s", question_id, exc)
        return None

    if response.answers is None or question_id not in response.answers:
        log.warning("gemini decision response missing '%s'", question_id)
        return None

    answer = response.answers[question_id]
    if not isinstance(answer, genai_decisions.NoulAnswer):
        log.warning(
            "unexpected answer type for '%s': %s", question_id, type(answer).__name__
        )
        return None

    return answer.noul, answer.confidence


async def openai_bio_fallback(
    client: Optional[openai.AsyncOpenAI],
    text: str,
    log: logging.Logger,
) -> Optional[bool]:
    if client is None:
        return None
    try:
        openai_resp = await client.chat.completions.create(
            model="gpt-6-luna",
            messages=[
                {"role": "system", "content": OPENAI_BIO_PROMPT},
                {"role": "user", "content": text},
            ],
        )
        raw_content = openai_resp.choices[0].message.content or ""
        verdict = raw_content.strip().lower().strip(".,!?:;\"'` ")
        log.info("openai spam check result for text '%s': %s", text, verdict)
        if verdict == "legit":
            return True
        if verdict == "spam":
            return False
        log.warning("ambiguous openai verdict '%s'; failing closed", raw_content)
        return None
    except Exception as exc:  # pylint: disable=broad-except
        log.warning("openai spam check failed: %s", exc)
        return None
