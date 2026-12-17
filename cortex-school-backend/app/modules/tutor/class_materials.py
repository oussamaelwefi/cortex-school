import hashlib
import uuid

from fastapi import HTTPException
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from ai.pdf import MAX_UPLOAD_BYTES, MIN_TEXT_QUALITY, OCRUnavailable, PDFImportError, extract_pdf, page_chunks, text_quality
from ai.retrieval import embed_passages
from modules.attendance.services import current_school_date
from modules.classrooms.services import _get_teacher_classroom_access
from modules.guardian_family.services import _active_year, _linked_students, _placements
from modules.teachers.services import _require_teacher_access
from modules.tutor.models import TutorClassBook, TutorClassMaterial, TutorClassPassage
from modules.tutor.schemas import PublishTutorMaterialRequest, TutorChildResponse, TutorMaterialResponse
from modules.tutor.services import normalize_book_search


MATERIAL_COLUMNS = (
    TutorClassMaterial.id,
    TutorClassMaterial.title,
    TutorClassMaterial.subject,
    TutorClassMaterial.grade_level,
    TutorClassBook.page_count,
    TutorClassBook.indexed_page_count,
)


def extract_class_pdf(pdf: bytes) -> tuple[int, dict[int, list[str]]]:
    try:
        total, pages = extract_pdf(pdf)
    except OCRUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    except PDFImportError as exc:
        raise HTTPException(422, str(exc)) from exc
    return total, {number: page_chunks(text) for number, text in pages.items()}


async def require_current_teacher_classes(
    session: AsyncSession, current_user: dict, classroom_ids: list[uuid.UUID],
) -> tuple[str, str]:
    teacher_id, organization_id = _require_teacher_access(current_user)
    today = await current_school_date(session, organization_id)
    for classroom_id in classroom_ids:
        _, year, assignment = await _get_teacher_classroom_access(session, classroom_id, current_user, today)
        if max(year.starts_on, assignment.effective_from) > today:
            raise HTTPException(404, "Classroom not found")
    return teacher_id, organization_id


def material_query(*columns):
    return select(*columns).select_from(TutorClassMaterial).join(TutorClassBook, TutorClassBook.id == TutorClassMaterial.book_id)


async def list_class_materials(
    session: AsyncSession, organization_id: str, classroom_id: uuid.UUID,
) -> list[TutorMaterialResponse]:
    rows = await session.execute(
        material_query(*MATERIAL_COLUMNS)
        .where(TutorClassMaterial.classroom_id == classroom_id, TutorClassBook.organization_id == organization_id)
        .order_by(TutorClassMaterial.created_at.desc(), TutorClassMaterial.id),
    )
    return [TutorMaterialResponse(**row._mapping) for row in rows]


async def publish_class_material(
    session: AsyncSession, current_user: dict, classroom_id: uuid.UUID, pdf: bytes,
    metadata: PublishTutorMaterialRequest,
) -> TutorMaterialResponse:
    classroom_ids = list(dict.fromkeys([classroom_id, *metadata.additional_classroom_ids]))
    async with session.begin():
        _, organization_id = await require_current_teacher_classes(session, current_user, classroom_ids)
        if len(pdf) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "Choose a PDF of 10 MB or less.")
        if b"%PDF-" not in pdf[:1024]:
            raise HTTPException(422, "Choose a valid PDF file.")
        digest = hashlib.sha256(pdf).hexdigest()
        existing_book = select(TutorClassBook.id).where(
            TutorClassBook.organization_id == organization_id, TutorClassBook.sha256 == digest,
        )
        book_id = await session.scalar(existing_book)
        # A previous import may have accepted a broken font mapping. Preserve
        # the book and its classroom links when the teacher uploads it again.
        repair = False
        if book_id is not None:
            excerpts = await session.scalars(
                select(TutorClassPassage.excerpt).where(TutorClassPassage.book_id == book_id)
            )
            repair = any(text_quality(text) < MIN_TEXT_QUALITY for text in excerpts)
    records = []
    if book_id is None or repair:
        total, chunks = await run_in_threadpool(extract_class_pdf, pdf)
        records = [
            TutorClassPassage(page=page, position=index, excerpt=excerpt, search_text=normalize_book_search(excerpt))
            for page, passages in chunks.items() for index, excerpt in enumerate(passages)
        ]
        await embed_passages(records)

    async with session.begin():
        # Recheck assignments after external processing, without holding a DB connection during OCR.
        teacher_id, organization_id = await require_current_teacher_classes(session, current_user, classroom_ids)
        if repair:
            await session.execute(
                update(TutorClassBook).where(TutorClassBook.id == book_id).values(indexed_page_count=len(chunks))
            )
            await session.execute(delete(TutorClassPassage).where(TutorClassPassage.book_id == book_id))
        elif book_id is None:
            book_id = await session.scalar(
                insert(TutorClassBook).values(
                    organization_id=organization_id, sha256=digest, pdf=pdf,
                    page_count=total, indexed_page_count=len(chunks),
                ).on_conflict_do_nothing(constraint="uq_tutor_class_book_school_hash").returning(TutorClassBook.id),
            )
            if book_id is None:
                book_id = (await session.execute(existing_book)).scalar_one()
                records = []
        for record in records:
            record.book_id = book_id
        session.add_all(records)
        await session.execute(insert(TutorClassMaterial).values([
            {"classroom_id": target, "book_id": book_id, "title": metadata.title, "subject": metadata.subject,
             "grade_level": metadata.grade_level, "published_by": teacher_id}
            for target in sorted(classroom_ids)
        ]).on_conflict_do_nothing(constraint="uq_tutor_class_material_class_book"))
        row = (await session.execute(
            material_query(*MATERIAL_COLUMNS)
            .where(TutorClassMaterial.classroom_id == classroom_id, TutorClassMaterial.book_id == book_id),
        )).one()
        return TutorMaterialResponse(**row._mapping)


async def unpublish_class_material(
    session: AsyncSession, current_user: dict, classroom_id: uuid.UUID, material_id: uuid.UUID,
) -> None:
    async with session.begin():
        await require_current_teacher_classes(session, current_user, [classroom_id])
        removed = await session.scalar(
            delete(TutorClassMaterial)
            .where(TutorClassMaterial.id == material_id, TutorClassMaterial.classroom_id == classroom_id)
            .returning(TutorClassMaterial.id),
        )
        if removed is None:
            raise HTTPException(404, "Study material not found.")


async def guardian_tutor_children(session: AsyncSession, current_user: dict):
    organization_id = current_user["organization_id"]
    students = await _linked_students(session, current_user["user_id"], organization_id)
    if not students:
        return [], {}
    today = await current_school_date(session, organization_id)
    year = await _active_year(session, organization_id, today)
    placements, _ = await _placements(session, [student.id for student in students], organization_id, year, today)
    return [
        TutorChildResponse(
            id=student.id, first_name=student.first_name, last_name=student.last_name,
            classroom_name=placements.get(student.id, {}).get("classroom_name"),
        )
        for student in students
    ], placements


async def child_classroom(session: AsyncSession, current_user: dict, student_id: uuid.UUID) -> uuid.UUID | None:
    children, placements = await guardian_tutor_children(session, current_user)
    if not any(child.id == student_id for child in children):
        raise HTTPException(404, "Child not found.")
    return placements.get(student_id, {}).get("classroom_id")


async def get_child_material(session: AsyncSession, current_user: dict, student_id: uuid.UUID, material_id: uuid.UUID, *columns):
    classroom_id = await child_classroom(session, current_user, student_id)
    row = (await session.execute(
        material_query(*columns).where(
            TutorClassMaterial.id == material_id,
            TutorClassMaterial.classroom_id == classroom_id,
            TutorClassBook.organization_id == current_user["organization_id"],
        ),
    )).one_or_none()
    if row is None:
        raise HTTPException(404, "Study material not found.")
    return row
