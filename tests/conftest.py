"""Run in an isolated, socket-only PostgreSQL cluster. Never use an existing database."""
from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

APP_ROLE = "jupiter_sample_app"


@pytest.fixture(scope="session")
def test_db():
    schema = Path(__file__).resolve().parents[1] / "db"
    with tempfile.TemporaryDirectory(prefix="jupiter-", dir="/tmp") as tmp, pytest.MonkeyPatch.context() as env:
        for key in list(os.environ):
            if key.startswith("PG"):
                env.delenv(key)
        env.setenv("PGHOST", tmp)
        env.setenv("PGUSER", "postgres")
        env.setenv("PGDATABASE", "postgres")
        data = str(Path(tmp) / "data")
        subprocess.run(["initdb", "-D", data, "-U", "postgres", "-A", "trust", "--no-locale", "-E", "UTF8"],
                       check=True, stdout=subprocess.DEVNULL)
        ctl = ["pg_ctl", "-D", data, "-w"]
        subprocess.run([*ctl, "-l", tmp + "/log", "-o", f"-h '' -k {tmp} -F", "start"], check=True)
        try:
            with psycopg.connect(host=tmp, dbname="postgres", autocommit=True) as conn:
                for name in ("base", "fact_store", "image_ontology", "relationships"):
                    conn.execute((schema / f"{name}.sql").read_text())
                conn.execute(f"""
                    CREATE ROLE {APP_ROLE} NOLOGIN NOSUPERUSER NOBYPASSRLS;
                    GRANT USAGE ON SCHEMA public TO {APP_ROLE};
                    GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {APP_ROLE};
                    GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {APP_ROLE};
                    GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO {APP_ROLE};
                """)
            yield "postgres"
        finally:
            subprocess.run([*ctl, "-m", "fast", "stop"], check=True)


@pytest.fixture
def admin(test_db) -> Iterator[psycopg.Connection]:
    """Superuser connection for setup that the app never does (tenants, products, precedence)."""
    with psycopg.connect(dbname=test_db, autocommit=True, row_factory=dict_row) as conn:
        yield conn


@pytest.fixture
def session(test_db):
    """``session(tenant_id)`` opens an app-role connection scoped to one tenant."""

    @contextmanager
    def open_session(tenant_id: int) -> Iterator[psycopg.Connection]:
        with psycopg.connect(dbname=test_db, autocommit=True, row_factory=dict_row) as conn:
            conn.execute(f"SET ROLE {APP_ROLE}")
            conn.execute("SELECT set_config('jupiter.tenant_id', %s, false)", (str(tenant_id),))
            yield conn

    return open_session


_counter = iter(range(1, 1_000_000))

# Products created before the first retailer belong to that retailer.
@pytest.fixture
def make_tenant(admin):
    def make(slug: str | None = None) -> int:
        slug = slug or f"tenant-{next(_counter)}"
        if not make.tenants and make.reserved is not None:  # claim the retailer held for earlier products
            tenant = make.reserved
            admin.execute("UPDATE tenants SET slug = %s, name = %s WHERE id = %s", (slug, f"Invented {slug}", tenant))
        else:
            tenant = admin.execute(
                "INSERT INTO tenants (slug, name) VALUES (%s, %s) RETURNING id", (slug, f"Invented {slug}")
            ).fetchone()["id"]
        make.tenants.append(tenant)
        return tenant

    make.tenants = []  # this test's retailers, in order
    make.reserved = None  # the retailer of products made before any of them
    return make


@pytest.fixture
def make_product(admin, make_tenant):
    """Invented product codes look like ``FS-0001``: never eight digits, never a real code."""

    def make(code: str | None = None, tenant: int | None = None) -> int:
        code = code or f"FS-{next(_counter):04d}"
        if tenant is None and not make_tenant.tenants and make_tenant.reserved is None:
            make_tenant.reserved = admin.execute(
                "INSERT INTO tenants (slug, name) VALUES (%s, 'Invented reserved retailer') RETURNING id",
                (f"reserved-{next(_counter)}",)).fetchone()["id"]
        owner = tenant or (make_tenant.tenants[0] if make_tenant.tenants else make_tenant.reserved)
        product = admin.execute(
            "INSERT INTO products (tenant_id, sku, name) VALUES (%s, %s, %s) RETURNING id",
            (owner, code, "합성 시험 제품")
        ).fetchone()["id"]
        return product

    return make


@pytest.fixture
def precedence(admin):
    def set_rank(tenant_id: int, field_key: str, source_system: str, rank: int) -> None:
        admin.execute(
            "INSERT INTO fact_source_precedence (tenant_id, field_key, source_system, rank) "
            "VALUES (%s, %s, %s, %s)",
            (tenant_id, field_key, source_system, rank),
        )

    return set_rank
