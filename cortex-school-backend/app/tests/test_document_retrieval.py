import base64
from io import BytesIO
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select
from fastapi import HTTPException
from pypdf import PageObject, PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from ai.pdf import OCRUnavailable, PDFImportError, extract_pdf, parse_scans, text_quality
from ai.retrieval import embed
from core.config import settings
from modules.reminders.policy import add_policy, search_policy
from modules.reminders.policy_pdf import pdf_policy_passages
from modules.tutor.class_materials import extract_class_pdf, publish_class_material
from modules.tutor.import_book import store_book
from modules.tutor.models import TutorClassBook, TutorClassPassage
from modules.tutor.schemas import PublishTutorMaterialRequest, StudyRequest, TutorBookResponse
from modules.tutor.services import build_activity, find_book_sources, find_sources, generate_study
from scripts.backfill_embeddings import backfill
from test_class_tutor_materials import lesson_pdf
from test_needs_review import seed_classroom
from test_tutor_generation import Model, summary


# Printable glyphs extracted from a legacy Arabic font on an otherwise text-only page.
BROKEN_FONT_TEXT = "»LƒZGó«ÑdG »æWƒdG õcôª∏d áXƒØﬁ ¥ƒ≤◊G ™«ªL c"


def parsed_response(url, files):
    annotations = [
        {"type": "file", "file": {"name": name, "content": [
            {"type": "text", "text": f'<file name="{name}">'}, {"type": "text", "text": text},
            {"type": "image_url", "image_url": {"url": "ignored"}}, {"type": "text", "text": "</file>"},
        ]}}
        for name, text in files
    ]
    return httpx.Response(200, request=httpx.Request("POST", url), json={
        "choices": [{"message": {"content": "Never index this model reply", "annotations": annotations}}],
    })


def test_reordered_and_duplicate_ocr_annotations():
    url = "https://openrouter.ai/api/v1/chat/completions"
    files = [("0005.pdf", "A &amp; B"), ("0002.pdf", "Texte")]
    assert parse_scans(parsed_response(url, files), [2, 5]) == {2: "Texte", 5: "A & B"}
    with pytest.raises(ValueError):
        parse_scans(parsed_response(url, files * 2), [2, 5])


def scanned_pdf(mixed=False):
    writer = PdfWriter()
    if mixed:
        writer.append(PdfReader(BytesIO(lesson_pdf())))
        writer.add_blank_page(100, 100)
    page = writer.add_blank_page(100, 100)
    image = DecodedStreamObject()
    image.set_data(bytes([0, 255, 255, 0]))
    image.update({
        NameObject("/Type"): NameObject("/XObject"),
        NameObject("/Subtype"): NameObject("/Image"),
        NameObject("/Width"): NumberObject(2),
        NameObject("/Height"): NumberObject(2),
        NameObject("/BitsPerComponent"): NumberObject(8),
        NameObject("/ColorSpace"): NameObject("/DeviceGray"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/XObject"): DictionaryObject({NameObject("/Scan"): writer._add_object(image)})
    })
    stream = DecodedStreamObject()
    stream.set_data(b"q 100 0 0 100 0 0 cm /Scan Do Q")
    page.replace_contents(stream)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def test_graph_preserves_short_text_and_ignores_blank_pages(monkeypatch):
    def unexpected_ocr(*args):
        pytest.fail("Readable text and blank pages do not require OCR")

    monkeypatch.setattr(settings.llm, "OPENROUTER_API_KEY", "example")
    monkeypatch.setattr("ai.pdf.read_scans", unexpected_ocr)
    # Do in a text string is not a PDF drawing operator.
    data = lesson_pdf().replace(b"Fractions represent equal parts of a whole.", b"Do the math.".ljust(43))
    assert extract_pdf(data) == (1, {1: "Do the math."})
    with pytest.raises(PDFImportError, match="no readable text"):
        extract_pdf(lesson_pdf(False))
    assert text_quality("الرياضيات\u200f ٢ × ٣ = ٦\nÉcole") == 1
    assert text_quality("Géométrie : côté × côté, 45°, a≤b, πr², √x, 5 €") == 1


@pytest.mark.parametrize("corrupt", ["\ufffd" * 60, "(cid:125)" * 10, "\ue022" * 50, BROKEN_FONT_TEXT])
def test_graph_uses_ocr_for_broken_text_even_without_images(monkeypatch, corrupt):
    monkeypatch.setattr(PageObject, "extract_text", lambda page: corrupt)
    with pytest.raises(OCRUnavailable, match="requires Mistral"):
        extract_pdf(lesson_pdf())
    monkeypatch.setattr(settings.llm, "OPENROUTER_API_KEY", "example")
    monkeypatch.setattr("ai.pdf.read_scans", lambda reader, numbers: {n: "Géométrie" for n in numbers})
    assert extract_pdf(lesson_pdf()) == (1, {1: "Géométrie"})
    monkeypatch.setattr("ai.pdf.read_scans", lambda reader, numbers: {1: corrupt})
    with pytest.raises(OCRUnavailable):
        extract_pdf(lesson_pdf())


def test_graph_groups_only_scans_and_preserves_page_range(monkeypatch):
    writer = PdfWriter()
    writer.append(PdfReader(BytesIO(scanned_pdf(mixed=True))))
    writer.append(PdfReader(BytesIO(scanned_pdf(mixed=True))))
    output = BytesIO()
    writer.write(output)
    calls = []

    def recognize(reader, numbers):
        calls.append(numbers)
        return {number: f"Scan {number}" for number in reversed(numbers)}

    monkeypatch.setattr(settings.llm, "OPENROUTER_API_KEY", "example")
    monkeypatch.setattr("ai.pdf.read_scans", recognize)
    total, texts = extract_pdf(output.getvalue(), first_page=2, last_page=6)
    assert calls == [[3, 6]]
    assert total == 6
    assert list(texts.items()) == [
        (3, "Scan 3"), (4, "Fractions represent equal parts of a whole."), (6, "Scan 6"),
    ]
    assert extract_pdf(output.getvalue(), first_page=4, last_page=5) == (6, {4: texts[4]})
    assert calls == [[3, 6]]


def test_graph_replaces_selectable_header_on_a_scan(monkeypatch):
    monkeypatch.setattr(PageObject, "extract_text", lambda page: "Chapter 1")
    monkeypatch.setattr(settings.llm, "OPENROUTER_API_KEY", "example")
    monkeypatch.setattr("ai.pdf.read_scans", lambda reader, numbers: {1: "Chapter 1\nFull content"})
    assert extract_pdf(scanned_pdf()) == (1, {1: "Chapter 1\nFull content"})


def test_ocr_only_sends_scans_and_preserves_page_numbers(monkeypatch):
    calls = []

    def post(self, url, *, json, timeout):
        assert url == "https://openrouter.ai/api/v1/chat/completions"
        assert self.headers["Authorization"] == "Bearer example"
        assert json["plugins"] == [{"id": "file-parser", "pdf": {"engine": "mistral-ocr"}}]
        assert json["model"] == settings.llm.OPENROUTER_OCR_MODEL
        _, upload = json["messages"][0]["content"]
        payload = upload["file"]["file_data"].split(",")[1]
        pages = PdfReader(BytesIO(base64.b64decode(payload))).pages
        assert len(pages) == 1 and not pages[0].extract_text()
        calls.append(url)
        return parsed_response(url, [(upload["file"]["filename"], "![img](img.jpg)\nمساحة المثلث")])

    monkeypatch.setattr(settings.llm, "OPENROUTER_API_KEY", "example")
    monkeypatch.setattr(httpx.Client, "post", post)
    assert extract_class_pdf(lesson_pdf())[0] == 1
    assert not calls
    assert extract_class_pdf(scanned_pdf()) == (1, {1: ["مساحة المثلث"]})
    assert pdf_policy_passages(scanned_pdf(mixed=True)) == [
        ("Page 1", "Fractions represent equal parts of a whole."),
        ("Page 3", "مساحة المثلث"),
    ]
    assert len(calls) == 2
    with pytest.raises(PDFImportError, match="too much text"):
        extract_pdf(scanned_pdf(), max_chars=3)


def test_unavailable_ocr_and_incomplete_responses(monkeypatch):
    monkeypatch.setattr(settings.llm, "OPENROUTER_API_KEY", "")
    with pytest.raises(HTTPException) as error:
        extract_class_pdf(scanned_pdf())
    assert error.value.status_code == 503
    monkeypatch.setattr(settings.llm, "OPENROUTER_API_KEY", "example")
    monkeypatch.setattr(httpx.Client, "post", lambda self, url, **kw: parsed_response(url, []))
    with pytest.raises(HTTPException) as error:
        extract_class_pdf(scanned_pdf(mixed=True))
    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_openrouter_auth_failure_keeps_provider_details_private(monkeypatch, caplog):
    monkeypatch.setattr(settings.llm, "OPENROUTER_API_KEY", "test-key-never-log")

    def rejected(self, url, **kwargs):
        return httpx.Response(401, request=httpx.Request("POST", url), text="private provider response")

    async def rejected_async(self, url, **kwargs):
        return rejected(self, url, **kwargs)

    monkeypatch.setattr(httpx.Client, "post", rejected)
    monkeypatch.setattr(httpx.AsyncClient, "post", rejected_async)
    with pytest.raises(HTTPException) as error:
        extract_class_pdf(scanned_pdf())
    assert error.value.status_code == 503
    assert await embed(["private school text"]) == [None]
    assert caplog.text.count("HTTP 401") == 2
    for value in ("test-key-never-log", "private provider response", "private school text"):
        assert value not in caplog.text and value not in error.value.detail


@pytest.fixture
def mistral(monkeypatch):
    calls = []

    async def post(self, url, *, headers, json):
        assert url == "https://openrouter.ai/api/v1/embeddings"
        assert headers["Authorization"] == "Bearer example"
        assert json["model"] == "mistralai/mistral-embed-2312"
        assert json["encoding_format"] == "float"
        calls.append(json["input"])
        data = []
        for index, text in enumerate(json["input"]):
            if text == "timeout":
                raise httpx.ReadTimeout("provider unavailable")
            vector = [0.0] * 1024
            vector[int(text in {"Triangles", "Geometry"})] = 1.0
            data.append({"index": index, "embedding": vector if text != "invalid" else [1]})
        return httpx.Response(200, request=httpx.Request("POST", url), json={"data": data[::-1]})

    monkeypatch.setattr(settings.llm, "OPENROUTER_API_KEY", "example")
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    return calls


@pytest.mark.asyncio
async def test_semantic_search_and_backfill_preserve_scope(db_session, mistral, monkeypatch):
    monkeypatch.setattr(settings.llm, "OPENROUTER_API_KEY", "")
    await add_policy(db_session, "school", "Rules", [("Arrival", "Cars"), ("Other", "Geometry")])
    await add_policy(db_session, "foreign", "Restricted", [("Other", "Cars")])
    assert not await search_policy(db_session, "school", ["vehicles"])
    monkeypatch.setattr(settings.llm, "OPENROUTER_API_KEY", "example")
    assert await backfill(db_session, "school") == 2
    assert await backfill(db_session, "school") == 0
    assert not await search_policy(db_session, "foreign", ["vehicles"])
    await add_policy(db_session, "foreign", "Other", [("Other", "Private")])
    rows = await search_policy(db_session, "school", ["vehicles"])
    assert [row.excerpt for row in rows] == ["Cars"]
    await add_policy(db_session, "school", "Fallback", [("Other", "timeout")])
    assert [row.excerpt for row in await search_policy(db_session, "school", ["timeout"])] == ["timeout"]
    assert await embed(["invalid"]) == [None]


@pytest.mark.asyncio
async def test_semantic_tutor_respects_page_range(db_session, mistral):
    await seed_classroom(db_session, organization_id="tutor")
    await db_session.commit()
    book, _, _ = await store_book(db_session, "tutor", "Book", scanned_pdf(mixed=True), {
        1: "Cars", 3: "Triangles",
    })
    for page, expected in ((None, [1]), (3, [])):
        request = StudyRequest(action="search", topic="vehicles", start_page=page)
        _, sources = await find_sources(db_session, "tutor", book, request)
        assert [source.page for source in sources] == expected
    assert len(mistral) == 3


@pytest.mark.asyncio
async def test_republish_repairs_unreadable_class_index_in_place(db_session, monkeypatch):
    seed = await seed_classroom(db_session, organization_id="school")
    await db_session.commit()

    async def access(*args):
        return "user_teacher", "school"

    monkeypatch.setattr("modules.tutor.class_materials.require_current_teacher_classes", access)
    pdf = lesson_pdf()
    args = (db_session, {}, seed.classroom.id, pdf, PublishTutorMaterialRequest(title="Math", subject="Math"))
    original = await publish_class_material(*args)
    async with db_session.begin():
        passage = (await db_session.scalars(select(TutorClassPassage))).one()
        passage.excerpt = BROKEN_FONT_TEXT
        book = TutorBookResponse(id=passage.book_id, title="Math", page_count=1, indexed_page_count=1)

    request = StudyRequest(action="summary", start_page=1)
    async with db_session.begin():
        sources = await find_book_sources(db_session, book, request, TutorClassPassage)
    monkeypatch.setattr("modules.tutor.services._consume_rate_limit", AsyncMock())
    monkeypatch.setattr(PageObject, "extract_text", lambda page: BROKEN_FONT_TEXT)
    with pytest.raises(HTTPException, match="reread") as unavailable:
        await build_activity(db_session, "school", "guardian", book, request, sources, class_material=True)
    assert unavailable.value.status_code == 503
    with pytest.raises(HTTPException) as failure:
        await publish_class_material(*args)
    assert failure.value.status_code == 503
    monkeypatch.setattr(settings.llm, "OPENROUTER_API_KEY", "example")
    monkeypatch.setattr("ai.pdf.read_scans", lambda reader, numbers: {1: "الأعداد العشرية"})
    monkeypatch.setattr("modules.tutor.class_materials.embed_passages", AsyncMock())
    assert await publish_class_material(*args) == original
    refreshed = await find_book_sources(db_session, book, request, TutorClassPassage)
    assert [source.excerpt for source in refreshed] == ["الأعداد العشرية"]


@pytest.mark.asyncio
async def test_class_summary_repairs_existing_book_without_republishing(db_session, monkeypatch, mistral):
    seed = await seed_classroom(db_session, organization_id="school")
    await db_session.commit()
    access = AsyncMock(return_value=("user_teacher", "school"))
    monkeypatch.setattr("modules.tutor.class_materials.require_current_teacher_classes", access)
    await publish_class_material(
        db_session, {}, seed.classroom.id, lesson_pdf(), PublishTutorMaterialRequest(title="Math", subject="Math"),
    )
    async with db_session.begin():
        passage = (await db_session.scalars(select(TutorClassPassage))).one()
        passage.excerpt = BROKEN_FONT_TEXT
        book = TutorBookResponse(id=passage.book_id, title="Math", page_count=1, indexed_page_count=1)
    request = StudyRequest(action="summary", start_page=1)
    limit = AsyncMock()
    monkeypatch.setattr("modules.tutor.services._consume_rate_limit", limit)
    monkeypatch.setattr(PageObject, "extract_text", lambda page: BROKEN_FONT_TEXT)
    calls = []

    def recognize(reader, numbers):
        assert not db_session.in_transaction()
        calls.append(numbers)
        return {1: "الجمع والطرح"}

    monkeypatch.setattr("ai.pdf.read_scans", recognize)
    model = Model(draft=summary("الجمع والطرح"))
    monkeypatch.setattr("modules.tutor.services.get_chat_model", lambda: model)
    for _ in range(2):
        async with db_session.begin():
            sources = await find_book_sources(db_session, book, request, TutorClassPassage)
        result = await build_activity(db_session, "school", "guardian", book, request, sources, class_material=True)
        assert result.status == "ready"
        assert result.sources[0].excerpt == "الجمع والطرح"
        assert result.source_ids == [result.sources[0].id]
    assert calls == [[1]]
    assert limit.await_count == 2
    assert mistral[-1] == ["الجمع والطرح"]
    assert "Respond in Arabic" in model.chain.ainvoke.call_args.args[0][0].content


@pytest.mark.asyncio
async def test_library_repairs_only_damaged_selected_pages(db_session, monkeypatch, mistral):
    await seed_classroom(db_session, organization_id="school")
    await db_session.commit()
    writer = PdfWriter()
    for _ in range(4):
        writer.append(PdfReader(BytesIO(lesson_pdf())))
    pdf = BytesIO()
    writer.write(pdf)
    book, _, _ = await store_book(db_session, "school", "Book", pdf.getvalue(), {
        1: BROKEN_FONT_TEXT, 2: "Readable", 3: BROKEN_FONT_TEXT, 4: BROKEN_FONT_TEXT,
    })
    monkeypatch.setattr("modules.tutor.services._consume_rate_limit", AsyncMock())
    monkeypatch.setattr(PageObject, "extract_text", lambda page: BROKEN_FONT_TEXT)
    calls = []

    def recognize(reader, numbers):
        calls.append(numbers)
        return {n: f"Recovered {n}" for n in numbers}

    monkeypatch.setattr("ai.pdf.read_scans", recognize)
    request = StudyRequest(action="search", start_page=1, end_page=3)
    for _ in range(2):
        result = await generate_study(db_session, "school", "guardian", book, request)
        assert [s.excerpt for s in result.sources] == ["Recovered 1", "Readable", "Recovered 3"]
    assert calls == [[1, 3]]
    assert mistral[-1] == ["Recovered 1", "Recovered 3"]

    # Before repair, the keyword cannot match the damaged fourth page.
    monkeypatch.setattr("ai.retrieval.embed", AsyncMock(return_value=[None]))
    query = StudyRequest(action="search", topic="Recovered", start_page=4)
    result = await generate_study(db_session, "school", "guardian", book, query)
    assert [source.excerpt for source in result.sources] == ["Recovered 4"]
    assert calls == [[1, 3], [4]]
    missing = query.model_copy(update={"topic": "unrelated"})
    assert (await generate_study(db_session, "school", "guardian", book, missing)).status == "no_sources"
    assert calls == [[1, 3], [4]]


@pytest.mark.asyncio
async def test_class_scan_is_embedded_once_and_semantically_searchable(db_session, mistral, monkeypatch):
    seed = await seed_classroom(db_session, organization_id="school")
    await db_session.commit()

    async def access(*args):
        return "user_teacher", "school"

    monkeypatch.setattr("modules.tutor.class_materials.require_current_teacher_classes", access)
    monkeypatch.setattr(httpx.Client, "post", lambda self, url, **kw: parsed_response(url, [("0003.pdf", "Cars")]))
    pdf = scanned_pdf(mixed=True)
    for _ in range(2):
        await publish_class_material(
            db_session, {}, seed.classroom.id, pdf, PublishTutorMaterialRequest(title="Lesson", subject="Science"),
        )
    assert mistral == [["Fractions represent equal parts of a whole.", "Cars"]]
    book_id = await db_session.scalar(select(TutorClassBook.id))
    book = TutorBookResponse(id=book_id, title="Lesson", page_count=3, indexed_page_count=2)
    sources = await find_book_sources(
        db_session, book, StudyRequest(action="search", topic="vehicles", start_page=3), TutorClassPassage,
    )
    assert [(source.page, source.excerpt) for source in sources] == [(3, "Cars")]
