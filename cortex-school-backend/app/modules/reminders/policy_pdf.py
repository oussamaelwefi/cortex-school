import textwrap
import uuid
from pathlib import PurePosixPath
from urllib.parse import quote

from fastapi import HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from ai.pdf import extract_pdf
from modules.reminders.policy import POLICY_PASSAGE_LENGTH, get_policy_file


PDF_DOWNLOAD_RESPONSES = {200: {"content": {"application/pdf": {"schema": {"type": "string", "format": "binary"}}}}}


async def policy_pdf_download(session: AsyncSession, organization_id: str, document_id: uuid.UUID) -> Response:
    policy = await get_policy_file(session, organization_id, document_id)
    if policy is None:
        raise HTTPException(404, "Policy PDF not found.")
    title, content = policy
    filename = quote(f"{title}.pdf", safe="")
    return Response(content, media_type="application/pdf", headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{filename}",
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    })


def pdf_policy_title(filename: str | None) -> str:
    basename = PurePosixPath((filename or "").replace("\\", "/")).stem
    title = " ".join(basename.replace("\0", "").split())[:200].strip()
    return title or "School policy"


def pdf_policy_passages(data: bytes) -> list[tuple[str, str]]:
    _, pages = extract_pdf(data)
    return [
        (f"Page {number}", chunk)
        for number, text in pages.items()
        for chunk in textwrap.wrap(" ".join(text.split()), width=POLICY_PASSAGE_LENGTH)
    ]
