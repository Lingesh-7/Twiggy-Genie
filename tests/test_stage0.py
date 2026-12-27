"""Stage 0 gates: app boots, health OK, seed is exact + idempotent, migrations exist."""

from pathlib import Path

from sqlalchemy import func, select

from twiggy.config import settings
from twiggy.db import SessionLocal
from twiggy.models import Dish, Restaurant
from twiggy.seed import seed

ROOT = Path(__file__).resolve().parent.parent


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "service": "twiggy-genie"}


def test_seed_counts_and_dataset_ids():
    db = SessionLocal()
    try:
        counts = seed(db)
        assert counts == {"restaurants": 120, "dishes": 3000}
        assert db.scalar(select(func.count(Restaurant.id))) == 120
        assert db.scalar(select(func.count(Dish.id))) == 3000
        r001 = db.get(Restaurant, "R001")
        d0001 = db.get(Dish, "D0001")
        assert r001 is not None and d0001 is not None
        assert d0001.name == "Mysore Masala Dosa"
        assert d0001.restaurant_id == "R001"
    finally:
        db.close()


def test_seed_is_idempotent():
    db = SessionLocal()
    try:
        seed(db)
        again = seed(db)
        assert again == {"restaurants": 120, "dishes": 3000}
        assert db.scalar(select(func.count(Dish.id))) == 3000
    finally:
        db.close()


def test_config_defaults():
    assert settings.confirmation_ttl_minutes == 10
    assert settings.jwt_secret  # set (test env overrides)


def test_alembic_initial_migration_exists():
    versions = list((ROOT / "alembic" / "versions").glob("*_initial_schema.py"))
    assert len(versions) == 1
    assert (ROOT / "alembic" / "env.py").exists()
    assert (ROOT / "alembic.ini").exists()
