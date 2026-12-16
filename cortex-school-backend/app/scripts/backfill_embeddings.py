"""Generate missing passage embeddings for one school, in resumable batches."""

import argparse
import asyncio

from sqlalchemy import bindparam, select, update

from ai.retrieval import BATCH_SIZE, embed
from core.config import settings
from core.db import SessionLocal
from modules.reminders.models import SchoolPolicyPassage
from modules.tutor.models import TutorBook, TutorClassBook, TutorClassPassage, TutorPassage


async def backfill(session, organization_id: str) -> int:
    count = 0
    for passage, book in (
        (SchoolPolicyPassage, None), (TutorPassage, TutorBook), (TutorClassPassage, TutorClassBook),
    ):
        statement = select(passage.id, passage.excerpt).where(passage.embedding.is_(None))
        if book is None:
            statement = statement.where(passage.organization_id == organization_id)
        else:
            statement = statement.join(book, passage.book_id == book.id).where(book.organization_id == organization_id)
        table = passage.__table__
        save = (
            update(table)
            .where(table.c.id == bindparam("passage_id"), table.c.embedding.is_(None))
            .values(embedding=bindparam("vector"))
        )
        while True:
            async with session.begin():
                rows = (await session.execute(statement.order_by(passage.id).limit(BATCH_SIZE))).all()
            if not rows:
                break
            vectors = await embed([row.excerpt for row in rows])
            if any(vector is None for vector in vectors):
                raise RuntimeError("Embedding batch unavailable. Retry to resume.")
            async with session.begin():
                await session.execute(save, [
                    {"passage_id": row.id, "vector": vector}
                    for row, vector in zip(rows, vectors, strict=True)
                ])
            count += len(rows)
    return count


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--organization", required=True)
    args = parser.parse_args()
    if not settings.llm.OPENROUTER_API_KEY:
        parser.error("Set OPENROUTER_API_KEY on the backend.")
    async with SessionLocal() as session:
        count = await backfill(session, args.organization)
    print(f"Embedded {count} passages.")


if __name__ == "__main__":
    asyncio.run(main())
