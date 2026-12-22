"""Recompute years of experience for every stored resume profile from its own
job dates, without calling the model again (the dates are already stored).

    uv run python -m scripts.recompute_years
"""

from datetime import date

from sqlalchemy import select

from app.ai.experience import total_years
from app.db.session import SessionLocal
from app.db.tenant import BYPASS_KEY
from app.models import ResumeProfile


def main() -> None:
    db = SessionLocal()
    db.info[BYPASS_KEY] = True  # an admin script, run as the table owner
    changed = 0
    for profile in db.scalars(select(ResumeProfile)):
        years = total_years(profile.data.get("experience", []), date.today())
        old = profile.data.get("total_years_experience")
        if years is not None and years != old:
            # Assign a new dict: SQLAlchemy doesn't notice in-place JSON edits.
            profile.data = {**profile.data, "total_years_experience": years}
            print(f"resume {profile.resume_id}: {old} -> {years} years")
            changed += 1
    db.commit()
    db.close()
    print(f"updated {changed} profile(s)")


if __name__ == "__main__":
    main()
