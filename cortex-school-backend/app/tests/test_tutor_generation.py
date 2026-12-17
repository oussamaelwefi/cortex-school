"""Tutor generation regressions without a database or live provider."""
import uuid
from unittest.mock import AsyncMock

import httpx
import pytest
from langchain_core.exceptions import OutputParserException
from langchain_core.messages import AIMessage
from openai import AuthenticationError, BadRequestError

from modules.tutor import services
from modules.tutor.schemas import (
    LessonDraft, LessonSectionDraft, QuestionDraft, QuestionsDraft, StudyRequest, TutorBookResponse, TutorSource,
)


def quiz_draft(source_key=1):
    return QuestionsDraft(questions=[
        QuestionDraft(
            prompt=f"احسب {index} + 2.", options=[str(index + offset) for offset in range(1, 5)],
            correct_option=2, answer=str(index + 2), explanation="نجمع العددين.", source_keys=[source_key],
        ) for index in range(1, 4)
    ])


class Model:
    def __init__(self, draft=None, failure=None, fallback=None):
        self.chain = AsyncMock()
        self.chain.ainvoke = AsyncMock(return_value=draft, side_effect=failure)
        self.ainvoke = AsyncMock(return_value=AIMessage(content=fallback or quiz_draft().model_dump_json()))

    def model_copy(self, **kwargs):
        return self

    def with_structured_output(self, schema, **kwargs):
        return self.chain


async def generate(monkeypatch, model):
    monkeypatch.setattr(services, "get_chat_model", lambda: model)
    source = TutorSource(id=uuid.uuid4(), page=4, excerpt="الجمع والطرح في مجموعة الأعداد العشرية")
    return await services.draft_activity(StudyRequest(action="quiz", start_page=4), "الرياضيات", [source])


def summary(text):
    return LessonDraft(
        title=text, takeaway=text,
        sections=[LessonSectionDraft(heading=text, body=text, calculation="10 − 3 = 7", source_keys=[1])],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("language,expected,answer", [
    (None, "Arabic", "الجمع والطرح في مجموعة الأعداد العشرية"),
    ("fr", "French", "Addition et soustraction des nombres décimaux"),
    ("en", "English", "Adding and subtracting decimals"),
])
async def test_class_summary_retries_wrong_script_and_honors_language(monkeypatch, language, expected, answer):
    model = Model(draft=summary("Основные понятия"), fallback=summary(answer).model_dump_json())
    monkeypatch.setattr(services, "get_chat_model", lambda: model)
    source = TutorSource(id=uuid.uuid4(), page=5, excerpt="أحدد النتيجة الصحيحة. 100,5 − 8,96")
    result = await services.draft_activity(
        StudyRequest(action="summary", start_page=5, language=language), "Math", [source], class_material=True,
    )
    assert result.lesson.title == answer
    assert result.source_ids == [source.id]
    for call in (model.chain.ainvoke, model.ainvoke):
        assert f"Respond in {expected}" in call.call_args.args[0][0].content


@pytest.mark.asyncio
async def test_wrong_script_on_both_attempts_never_displays_summary(monkeypatch):
    wrong = summary("Основные понятия")
    model = Model(draft=wrong, fallback=wrong.model_dump_json())
    monkeypatch.setattr(services, "get_chat_model", lambda: model)
    monkeypatch.setattr(services, "_consume_rate_limit", AsyncMock())
    source = TutorSource(id=uuid.uuid4(), page=5, excerpt="أحدد النتيجة الصحيحة")
    book = TutorBookResponse(id=uuid.uuid4(), title="Math", page_count=5, indexed_page_count=5)
    result = await services.build_activity(
        AsyncMock(), "school", "guardian", book, StudyRequest(action="summary", start_page=5), [source], class_material=True,
    )
    assert result.status == "generation_unavailable"
    assert result.lesson is None and result.sources == [source]


@pytest.mark.asyncio
async def test_valid_quiz_needs_only_one_provider_request(monkeypatch):
    model = Model(draft=quiz_draft())
    result = await generate(monkeypatch, model)
    assert result.status == "ready"
    assert len(result.questions) == 3
    assert result.questions[0].answer == result.questions[0].options[1]
    model.ainvoke.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    OutputParserException("unparseable tool arguments"),
    BadRequestError("tool calling unsupported", response=httpx.Response(
        400, request=httpx.Request("POST", "https://example.invalid")), body=None),
    None,
])
async def test_unusable_structured_output_retries_with_json(monkeypatch, failure):
    model = Model(failure=failure)
    result = await generate(monkeypatch, model)
    assert result.status == "ready"
    assert len(result.questions) == 3
    model.ainvoke.assert_awaited_once()
    assert "JSON object matching this schema" in model.ainvoke.call_args.args[0][0].content


@pytest.mark.asyncio
async def test_invalid_citations_are_retried_and_still_validated(monkeypatch):
    model = Model(draft=quiz_draft(999), fallback=quiz_draft(999).model_dump_json())
    with pytest.raises(ValueError, match="Invalid textbook citations"):
        await generate(monkeypatch, model)
    model.ainvoke.assert_awaited_once()


@pytest.mark.asyncio
async def test_fenced_json_is_accepted_but_malformed_quizzes_are_rejected(monkeypatch):
    model = Model(fallback=f"```json\n{quiz_draft().model_dump_json()}\n```")
    assert (await generate(monkeypatch, model)).status == "ready"
    invalid = quiz_draft()
    invalid.questions[0].options = ["3", "3", "4", "5"]
    model = Model(fallback=invalid.model_dump_json())
    with pytest.raises(ValueError, match="Invalid quiz options"):
        await generate(monkeypatch, model)


@pytest.mark.asyncio
async def test_authentication_errors_do_not_trigger_another_provider_request(monkeypatch):
    failure = AuthenticationError("invalid key", response=httpx.Response(
        401, request=httpx.Request("POST", "https://example.invalid")), body=None)
    model = Model(failure=failure)
    with pytest.raises(AuthenticationError):
        await generate(monkeypatch, model)
    model.ainvoke.assert_not_awaited()
