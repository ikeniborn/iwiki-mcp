"""PostgreSQL personal-token authentication and authorization contract."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
import base64
import hashlib

import pytest

from iwiki_mcp.engine.config import Config


pytestmark = pytest.mark.postgres_integration


def _cfg():
    return Config(
        base_url="http://example.invalid/v1",
        api_key="test",
        embed_model="fixture-model",
        dimensions=3,
        chunk_size=512,
        chunk_overlap=64,
        summary_max=400,
        top_k=8,
        score_threshold=0.0,
        graph_depth=2,
        ignore=None,
        seed_top_k=2,
        bfs_top_k=10,
        seed_threshold=0.0,
    )


def _embed(_config, texts):
    return [[1.0, 0.0, 0.0] for _text in texts]


def _markdown(title):
    return (
        "---\n"
        "type: concept\n"
        f"title: {title}\n"
        f"description: {title} description\n"
        "tags: [fixture]\n"
        "status: stable\n"
        "---\n"
        f"# {title}\n\n"
        f"## Details\n{title} body\n"
    )


@pytest.fixture
def auth_store(clean_postgres):
    from iwiki_mcp.postgres.auth import AuthStore
    from iwiki_mcp.postgres.migrations import MigrationSettings, run_migrations

    run_migrations(
        MigrationSettings(
            dsn=clean_postgres,
            embed_model="fixture-model",
            embed_dimensions=3,
            statement_timeout_ms=30_000,
            lock_timeout_ms=5_000,
        )
    )
    store = AuthStore(clean_postgres)
    store.create_wiki("wiki-a", "wiki-a")
    store.create_domain("wiki-a", "docs")
    store.create_domain("wiki-a", "private")
    store.create_wiki("wiki-b", "wiki-b")
    store.create_domain("wiki-b", "docs")
    return store


def test_token_is_256_bit_one_time_secret_and_database_stores_only_digest(
    auth_store,
):
    import psycopg

    created = auth_store.create_token(
        "wiki-a", "alice", read_domains=["docs"], write_domains=["docs"]
    )
    token = created["token"]
    token_id, secret = auth_store.parse_token(token)

    assert len(secret) == 32
    assert created["token_id"] == token_id
    assert created["read_domains"] == ["docs"]
    assert created["write_domains"] == ["docs"]

    with psycopg.connect(auth_store.dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT token_digest, owner FROM iwiki.tokens WHERE token_id = %s",
                (token_id,),
            )
            digest, owner = cursor.fetchone()
    assert bytes(digest) == hashlib.sha256(token.encode()).digest()
    assert token.encode() not in bytes(digest)
    assert secret not in bytes(digest)
    assert owner == "alice"


def test_authentication_returns_immutable_one_wiki_context(auth_store):
    created = auth_store.create_token(
        "wiki-a", "alice", read_domains=["docs", "private"], write_domains=["docs"]
    )

    context = auth_store.authenticate(created["token"])

    assert context.iwiki_id == "wiki-a"
    assert context.read_domains == ("docs", "private")
    assert context.write_domains == ("docs",)
    assert context.can_create_domain is False
    assert context.managed_domains == ()
    assert context.can_manage_grants("docs") is False
    with pytest.raises(FrozenInstanceError):
        context.iwiki_id = "wiki-b"


def test_domain_identifier_is_strict_and_shared():
    from iwiki_mcp.postgres.auth import validate_domain_identifier

    assert validate_domain_identifier("new-project") == "new-project"
    for value in ("", " docs", "docs ", ".hidden", "a/b", "a\\b"):
        with pytest.raises(ValueError, match="domain identifier is invalid"):
            validate_domain_identifier(value)


def test_context_narrowing_preserves_management_authority():
    from iwiki_mcp.postgres.auth import AuthContext

    context = AuthContext(
        iwiki_id="wiki-a",
        token_id="token-a",
        read_domains=("docs",),
        write_domains=("docs",),
        primary="docs",
        can_create_domain=True,
        managed_domains=("private",),
    )

    narrowed = context.narrow(read_domains=("docs",), write_domains=())

    assert narrowed.primary is None
    assert narrowed.can_create_domain is True
    assert narrowed.managed_domains == ("private",)
    assert narrowed.can_manage_grants("private") is True


@pytest.mark.parametrize(
    ("read_domains", "write_domains", "message"),
    [
        ([], [], "read grant is required"),
        (["missing"], [], "domain grant does not exist"),
        (["docs"], ["private"], "write grant must also be readable"),
    ],
)
def test_token_creation_requires_explicit_existing_safe_grants(
    auth_store, read_domains, write_domains, message
):
    with pytest.raises(ValueError, match=message):
        auth_store.create_token(
            "wiki-a",
            "alice",
            read_domains=read_domains,
            write_domains=write_domains,
        )


def test_create_only_token_requires_creation_authority(auth_store):
    created = auth_store.create_token(
        "wiki-a",
        "provisioner",
        read_domains=[],
        write_domains=[],
        can_create_domain=True,
    )

    context = auth_store.authenticate(created["token"])

    assert context.can_create_domain is True
    assert context.read_domains == ()
    assert context.write_domains == ()
    assert context.primary is None

    with pytest.raises(ValueError, match="write grant must also be readable"):
        auth_store.create_token(
            "wiki-a",
            "invalid provisioner",
            read_domains=[],
            write_domains=["docs"],
            can_create_domain=True,
        )


def test_authentication_loads_content_and_management_authority(auth_store):
    import psycopg

    created = auth_store.create_token(
        "wiki-a", "manager", read_domains=["docs"], write_domains=[]
    )
    with psycopg.connect(auth_store.dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE iwiki.tokens SET can_create_domain = true "
                "WHERE iwiki_id = %s AND token_id = %s",
                ("wiki-a", created["token_id"]),
            )
            cursor.execute(
                "INSERT INTO iwiki.token_domain_management_grants "
                "(iwiki_id, token_id, domain_id, can_manage_grants) "
                "SELECT %s, %s, domain_id, true FROM iwiki.domains "
                "WHERE iwiki_id = %s AND slug = %s",
                (
                    "wiki-a",
                    created["token_id"],
                    "wiki-a",
                    "private",
                ),
            )

    context = auth_store.authenticate(created["token"])

    assert context.can_create_domain is True
    assert context.read_domains == ("docs",)
    assert context.write_domains == ()
    assert context.managed_domains == ("private",)
    assert context.primary is None


def test_authentication_keeps_three_statements_with_combined_authority_query():
    from iwiki_mcp.postgres.auth import AuthStore

    secret = b"x" * 32
    encoded = base64.urlsafe_b64encode(secret).decode().rstrip("=")
    token = f"iwiki_token-a_{encoded}"
    digest = hashlib.sha256(token.encode()).digest()
    statements = []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, statement, _parameters=None):
            statements.append(" ".join(statement.split()))

        def fetchone(self):
            return "wiki-a", digest, True

        def fetchall(self):
            return [
                ("docs", True, True, False),
                ("private", None, None, True),
            ]

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def cursor(self):
            return Cursor()

    store = AuthStore("unused", connection_factory=Connection)

    context = store.authenticate(token)

    assert len(statements) == 3
    assert "token_domain_grants" in statements[1]
    assert "token_domain_management_grants" in statements[1]
    assert context.can_create_domain is True
    assert context.read_domains == ("docs",)
    assert context.write_domains == ("docs",)
    assert context.managed_domains == ("private",)
    assert context.primary == "docs"


def _provisioner(auth_store, owner="provisioner"):
    created = auth_store.create_token(
        "wiki-a",
        owner,
        read_domains=[],
        write_domains=[],
        can_create_domain=True,
    )
    return created, auth_store.authenticate(created["token"])


def _domain_authority_rows(auth_store, domain):
    import psycopg

    with psycopg.connect(auth_store.dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT d.slug, g.token_id, g.can_read, g.can_write, "
                "m.token_id, m.can_manage_grants "
                "FROM iwiki.domains d "
                "LEFT JOIN iwiki.token_domain_grants g "
                "ON g.iwiki_id = d.iwiki_id AND g.domain_id = d.domain_id "
                "LEFT JOIN iwiki.token_domain_management_grants m "
                "ON m.iwiki_id = d.iwiki_id AND m.domain_id = d.domain_id "
                "WHERE d.iwiki_id = %s AND d.slug = %s "
                "ORDER BY g.token_id, m.token_id",
                ("wiki-a", domain),
            )
            return cursor.fetchall()


def test_provision_domain_is_atomic_idempotent_and_scoped(auth_store):
    from iwiki_mcp.postgres.auth import AccessError

    _created, context = _provisioner(auth_store)

    assert auth_store.provision_domain(context, "new-project") == {
        "domain": "new-project",
        "already_existed": False,
    }
    first_rows = _domain_authority_rows(auth_store, "new-project")
    assert first_rows == [
        (
            "new-project",
            context.token_id,
            True,
            True,
            context.token_id,
            True,
        )
    ]

    assert auth_store.provision_domain(context, "new-project") == {
        "domain": "new-project",
        "already_existed": True,
    }
    assert _domain_authority_rows(auth_store, "new-project") == first_rows

    with pytest.raises(AccessError, match="access denied"):
        auth_store.provision_domain(context, "docs")


@pytest.mark.parametrize("fail_at", [1, 2, 3])
def test_provision_domain_rolls_back_after_each_bootstrap_write(
    auth_store, fail_at
):
    import psycopg

    _created, context = _provisioner(auth_store, owner=f"failure-{fail_at}")
    writes = 0

    class FailingCursor:
        def __init__(self, cursor):
            self._cursor = cursor

        def __enter__(self):
            self._cursor.__enter__()
            return self

        def __exit__(self, *args):
            return self._cursor.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self._cursor, name)

        def execute(self, statement, parameters=None):
            nonlocal writes
            normalized = " ".join(statement.split())
            if normalized.startswith(
                (
                    "SELECT iwiki.create_domain_for_principal",
                    "INSERT INTO iwiki.token_domain_grants",
                    "INSERT INTO iwiki.token_domain_management_grants",
                )
            ):
                writes += 1
                if writes == fail_at:
                    raise RuntimeError("injected bootstrap failure")
            return self._cursor.execute(statement, parameters)

    class FailingConnection:
        def __init__(self):
            self._connection = psycopg.connect(auth_store.dsn)

        def __enter__(self):
            self._connection.__enter__()
            return self

        def __exit__(self, *args):
            return self._connection.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self._connection, name)

        def cursor(self):
            return FailingCursor(self._connection.cursor())

    failing_store = type(auth_store)(
        auth_store.dsn, connection_factory=FailingConnection
    )
    domain = f"rollback-{fail_at}"

    with pytest.raises(RuntimeError, match="injected bootstrap failure"):
        failing_store.provision_domain(context, domain)

    assert _domain_authority_rows(auth_store, domain) == []


def test_competing_domain_creators_cannot_take_each_others_grants(auth_store):
    from iwiki_mcp.postgres.auth import AccessError

    _first, first_context = _provisioner(auth_store, owner="first")
    _second, second_context = _provisioner(auth_store, owner="second")

    def provision(context):
        try:
            return auth_store.provision_domain(context, "contended")
        except AccessError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(provision, (first_context, second_context)))

    assert results.count("access denied") == 1
    assert sum(isinstance(result, dict) for result in results) == 1
    rows = _domain_authority_rows(auth_store, "contended")
    content_tokens = {row[1] for row in rows if row[1] is not None}
    management_tokens = {row[4] for row in rows if row[4] is not None}
    assert len(content_tokens) == 1
    assert management_tokens == content_tokens


def test_provision_domain_rechecks_active_creation_authority(auth_store):
    import psycopg

    from iwiki_mcp.postgres.auth import AccessError

    created, context = _provisioner(auth_store)
    with psycopg.connect(auth_store.dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE iwiki.tokens SET can_create_domain = false "
                "WHERE iwiki_id = %s AND token_id = %s",
                (context.iwiki_id, context.token_id),
            )

    with pytest.raises(AccessError, match="access denied"):
        auth_store.provision_domain(context, "too-late")

    auth_store.revoke_token(created["token_id"])
    with pytest.raises(AccessError, match="access denied"):
        auth_store.provision_domain(context, "revoked")


def test_domain_grant_lifecycle_preserves_management_authority(auth_store):
    import psycopg

    _manager, creation_context = _provisioner(auth_store)
    auth_store.provision_domain(creation_context, "managed")
    manager = auth_store.authenticate(_manager["token"])
    target = auth_store.create_token(
        "wiki-a", "target", read_domains=["docs"], write_domains=[]
    )
    with psycopg.connect(auth_store.dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO iwiki.token_domain_management_grants "
                "(iwiki_id, token_id, domain_id, can_manage_grants) "
                "SELECT %s, %s, domain_id, true FROM iwiki.domains "
                "WHERE iwiki_id = %s AND slug = %s",
                ("wiki-a", target["token_id"], "wiki-a", "managed"),
            )

    assert auth_store.set_domain_grant(
        manager,
        "managed",
        target["token_id"],
        can_read=True,
        can_write=True,
    ) == {
        "domain": "managed",
        "token_id": target["token_id"],
        "can_read": True,
        "can_write": True,
    }
    listed = auth_store.list_domain_grants(manager, "managed")
    target_row = next(
        row for row in listed if row["token_id"] == target["token_id"]
    )
    assert target_row == {
        "token_id": target["token_id"],
        "owner": "target",
        "can_read": True,
        "can_write": True,
        "can_manage_grants": True,
    }

    assert auth_store.revoke_domain_grant(
        manager, "managed", target["token_id"]
    ) == {
        "domain": "managed",
        "token_id": target["token_id"],
        "revoked": True,
    }
    assert auth_store.revoke_domain_grant(
        manager, "managed", target["token_id"]
    )["revoked"] is False
    with psycopg.connect(auth_store.dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT can_manage_grants "
                "FROM iwiki.token_domain_management_grants "
                "WHERE iwiki_id = %s AND token_id = %s",
                ("wiki-a", target["token_id"]),
            )
            assert cursor.fetchone() == (True,)


def test_domain_grants_reject_invalid_or_unauthorized_mutations(auth_store):
    import psycopg

    from iwiki_mcp.postgres.auth import AccessError

    manager_created, creation_context = _provisioner(auth_store)
    auth_store.provision_domain(creation_context, "managed")
    manager = auth_store.authenticate(manager_created["token"])
    target = auth_store.create_token(
        "wiki-a", "target", read_domains=["docs"], write_domains=[]
    )
    foreign = auth_store.create_token(
        "wiki-b", "foreign", read_domains=["docs"], write_domains=[]
    )

    for can_read, can_write in ((False, False), (False, True), (1, True)):
        with pytest.raises(ValueError):
            auth_store.set_domain_grant(
                manager,
                "managed",
                target["token_id"],
                can_read=can_read,
                can_write=can_write,
            )

    for token_id in (
        manager.token_id,
        foreign["token_id"],
        "missing-token",
    ):
        with pytest.raises(AccessError, match="access denied"):
            auth_store.set_domain_grant(
                manager,
                "managed",
                token_id,
                can_read=True,
                can_write=False,
            )

    auth_store.revoke_token(target["token_id"])
    with pytest.raises(AccessError, match="access denied"):
        auth_store.revoke_domain_grant(
            manager, "managed", target["token_id"]
        )

    with psycopg.connect(auth_store.dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "DELETE FROM iwiki.token_domain_management_grants "
                "WHERE iwiki_id = %s AND token_id = %s",
                (manager.iwiki_id, manager.token_id),
            )

    with pytest.raises(AccessError, match="access denied"):
        auth_store.list_domain_grants(manager, "managed")


def test_token_is_bound_to_one_wiki_even_when_slugs_overlap(auth_store):
    created = auth_store.create_token(
        "wiki-a", "alice", read_domains=["docs"], write_domains=[]
    )

    context = auth_store.authenticate(created["token"])

    assert context.iwiki_id == "wiki-a"
    assert context.can_read("docs")
    assert not context.can_write("docs")


def test_unknown_malformed_revoked_and_disabled_tokens_are_rejected(auth_store):
    created = auth_store.create_token(
        "wiki-a", "alice", read_domains=["docs"], write_domains=[]
    )

    assert auth_store.authenticate("") is None
    assert auth_store.authenticate("not-a-token") is None
    assert auth_store.authenticate(created["token"] + "x") is None
    auth_store.revoke_token(created["token_id"])
    assert auth_store.authenticate(created["token"]) is None

    second = auth_store.create_token(
        "wiki-a", "alice", read_domains=["docs"], write_domains=[]
    )
    auth_store.set_wiki_active("wiki-a", False)
    assert auth_store.authenticate(second["token"]) is None


def test_revoke_token_removes_content_and_management_grants(auth_store):
    import psycopg

    created, context = _provisioner(auth_store)
    auth_store.provision_domain(context, "owned")

    assert auth_store.revoke_token(created["token_id"]) is True

    with psycopg.connect(auth_store.dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT "
                "(SELECT count(*) FROM iwiki.token_domain_grants "
                "WHERE iwiki_id = %s AND token_id = %s), "
                "(SELECT count(*) "
                "FROM iwiki.token_domain_management_grants "
                "WHERE iwiki_id = %s AND token_id = %s)",
                (
                    context.iwiki_id,
                    context.token_id,
                    context.iwiki_id,
                    context.token_id,
                ),
            )
            assert cursor.fetchone() == (0, 0)


def test_last_used_is_updated_at_most_once_per_five_minutes(auth_store):
    created = auth_store.create_token(
        "wiki-a", "alice", read_domains=["docs"], write_domains=[]
    )
    start = datetime(2026, 8, 14, 0, 0, tzinfo=timezone.utc)

    assert auth_store.authenticate(created["token"], now=start) is not None
    first = auth_store.last_used_at(created["token_id"])
    assert auth_store.authenticate(
        created["token"], now=start + timedelta(minutes=4)
    ) is not None
    assert auth_store.last_used_at(created["token_id"]) == first
    assert auth_store.authenticate(
        created["token"], now=start + timedelta(minutes=5)
    ) is not None
    assert auth_store.last_used_at(created["token_id"]) == start + timedelta(minutes=5)


def test_context_narrowing_never_expands_grants(auth_store):
    created = auth_store.create_token(
        "wiki-a", "alice", read_domains=["docs", "private"], write_domains=["docs"]
    )
    context = auth_store.authenticate(created["token"])

    narrowed = context.narrow(
        read_domains=["docs"], write_domains=["docs"], primary="docs"
    )
    assert narrowed.read_domains == ("docs",)
    assert narrowed.write_domains == ("docs",)
    assert narrowed.primary == "docs"
    with pytest.raises(PermissionError, match="read scope cannot be expanded"):
        narrowed.narrow(
            read_domains=["docs", "private"],
            write_domains=["docs"],
            primary="docs",
        )


def test_postgres_backend_rechecks_tenant_and_domain_acl(auth_store):
    import psycopg

    from iwiki_mcp.postgres.store import PostgresStore

    admin = PostgresStore(auth_store.dsn, "wiki-a", _cfg(), embedder=_embed)
    admin.write_page("docs", "visible", _markdown("Visible"))
    admin.write_page("private", "secret", _markdown("Secret"))
    created = auth_store.create_token(
        "wiki-a", "alice", read_domains=["docs"], write_domains=["docs"]
    )
    context = auth_store.authenticate(created["token"])
    scoped = PostgresStore(
        auth_store.dsn,
        "wiki-a",
        _cfg(),
        embedder=_embed,
        auth_context=context,
    )

    assert scoped.list_domains() == ["docs"]
    assert scoped.read_page("docs", "visible")["slug"] == "visible"
    linked = _markdown("Linked").replace(
        "Linked body", "[Secret](iwiki://private/secret.md)"
    )
    scoped.write_page("docs", "linked", linked)
    with psycopg.connect(auth_store.dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT target_page_id FROM iwiki.links "
                "WHERE iwiki_id = %s AND target_domain = %s",
                ("wiki-a", "private"),
            )
            assert cursor.fetchone() == (None,)
    with pytest.raises(PermissionError, match="access denied"):
        scoped.read_page("private", "secret")
    with pytest.raises(PermissionError, match="access denied"):
        scoped.write_page("private", "new", _markdown("New"))
    with pytest.raises(PermissionError, match="access denied"):
        scoped.create_domain("new-domain")
    with pytest.raises(PermissionError, match="access denied"):
        PostgresStore(
            auth_store.dsn,
            "wiki-b",
            _cfg(),
            embedder=_embed,
            auth_context=context,
        )


def test_runtime_principal_specification_grants_and_cross_tenant_rls(auth_store):
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    from tests.postgres.conftest import create_runtime_role, drop_runtime_role

    from iwiki_mcp.postgres.store import provision_runtime_grant

    page_ids = {}
    domain_ids = {}
    with psycopg.connect(auth_store.dsn) as connection:
        with connection.cursor() as cursor:
            for iwiki_id in ("wiki-a", "wiki-b"):
                cursor.execute(
                    "SELECT domain_id FROM iwiki.domains "
                    "WHERE iwiki_id = %s AND slug = 'docs'",
                    (iwiki_id,),
                )
                domain_ids[iwiki_id] = cursor.fetchone()[0]
                cursor.execute(
                    "INSERT INTO iwiki.pages "
                    "(iwiki_id, domain_id, slug, markdown) "
                    "VALUES (%s, %s, 'spec', '# Spec') RETURNING page_id",
                    (iwiki_id, domain_ids[iwiki_id]),
                )
                page_ids[iwiki_id] = cursor.fetchone()[0]
                cursor.execute(
                    "INSERT INTO iwiki.specification_scenarios "
                    "(iwiki_id, domain_id, scenario_id, page_id, page_slug, "
                    "title, heading, anchor, source_hash, items, page_revision) "
                    "VALUES (%s, %s, 'stable-id', %s, 'spec', 'Stable', "
                    "'Stable', 'stable', %s, '[]', 1)",
                    (iwiki_id, domain_ids[iwiki_id], page_ids[iwiki_id], "a" * 64),
                )
                cursor.execute(
                    "INSERT INTO iwiki.specification_projection_state "
                    "(iwiki_id, domain_id, markdown_revision, "
                    "projection_revision, scenario_count, binding_count) "
                    "VALUES (%s, %s, 'markdown-1', 'projection-1', 1, 0)",
                    (iwiki_id, domain_ids[iwiki_id]),
                )

    role, password = create_runtime_role(auth_store.dsn, prefix="specification")
    try:
        provision_runtime_grant(
            auth_store.dsn,
            principal=role,
            iwiki_id="wiki-a",
            read_domains=["docs"],
            write_domains=["docs"],
            runtime="direct",
        )
        with psycopg.connect(auth_store.dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT rolbypassrls FROM pg_roles WHERE rolname = %s",
                    (role,),
                )
                assert cursor.fetchone() == (False,)
                for table in (
                    "specification_scenarios",
                    "specification_bindings",
                    "specification_evidence",
                    "specification_projection_state",
                ):
                    cursor.execute(
                        "SELECT has_table_privilege(%s, %s, 'SELECT') "
                        "AND has_table_privilege(%s, %s, 'INSERT') "
                        "AND has_table_privilege(%s, %s, 'UPDATE') "
                        "AND has_table_privilege(%s, %s, 'DELETE')",
                        (
                            role,
                            f"iwiki.{table}",
                            role,
                            f"iwiki.{table}",
                            role,
                            f"iwiki.{table}",
                            role,
                            f"iwiki.{table}",
                        ),
                    )
                    assert cursor.fetchone() == (True,)

        values = conninfo_to_dict(auth_store.dsn)
        runtime_dsn = make_conninfo(
            **{**values, "user": role, "password": password}
        )
        with psycopg.connect(runtime_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT iwiki_id FROM iwiki.specification_scenarios ORDER BY 1"
                )
                assert cursor.fetchall() == [("wiki-a",)]
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    with connection.transaction():
                        cursor.execute(
                            "INSERT INTO iwiki.specification_scenarios "
                            "(iwiki_id, domain_id, scenario_id, page_id, page_slug, "
                            "title, heading, anchor, source_hash, items, "
                            "page_revision) VALUES ('wiki-b', %s, 'forbidden', "
                            "%s, 'spec', 'Forbidden', 'Forbidden', 'forbidden', "
                            "%s, '[]', 1)",
                            (domain_ids["wiki-b"], page_ids["wiki-b"], "b" * 64),
                        )
    finally:
        drop_runtime_role(auth_store.dsn, role)


def test_read_only_runtime_principal_cannot_delete_specification_rows(auth_store):
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    from tests.postgres.conftest import create_runtime_role, drop_runtime_role

    from iwiki_mcp.postgres.store import provision_runtime_grant

    with psycopg.connect(auth_store.dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT domain_id FROM iwiki.domains "
                "WHERE iwiki_id = 'wiki-a' AND slug = 'docs'"
            )
            domain_id = cursor.fetchone()[0]
            cursor.execute(
                "INSERT INTO iwiki.pages (iwiki_id, domain_id, slug, markdown) "
                "VALUES ('wiki-a', %s, 'readonly-spec', '# Spec') "
                "RETURNING page_id",
                (domain_id,),
            )
            page_id = cursor.fetchone()[0]
            cursor.execute(
                "INSERT INTO iwiki.specification_scenarios "
                "(iwiki_id, domain_id, scenario_id, page_id, page_slug, title, "
                "heading, anchor, source_hash, items, page_revision) VALUES "
                "('wiki-a', %s, 'read-only', %s, 'readonly-spec', 'Read only', "
                "'Read only', 'read-only', %s, '[]', 1)",
                (domain_id, page_id, "a" * 64),
            )
            cursor.execute(
                "INSERT INTO iwiki.specification_bindings "
                "(iwiki_id, domain_id, scenario_id, binding_id, relation, phase, "
                "selector_kind, selector) VALUES "
                "('wiki-a', %s, 'read-only', 'binding-a', 'implements', 'when', "
                "'symbol', 'app.handle')",
                (domain_id,),
            )
            cursor.execute(
                "INSERT INTO iwiki.specification_evidence "
                "(iwiki_id, domain_id, scenario_id, binding_id, state, targets, "
                "unresolved_reference, graph_revision, graph_state_fingerprint, "
                "specification_source_hash, checked_at, reason) VALUES "
                "('wiki-a', %s, 'read-only', 'binding-a', 'resolved', "
                "'[\"symbol-a\"]', NULL, 'graph-1', %s, %s, "
                "CURRENT_TIMESTAMP, NULL)",
                (domain_id, "sha256:" + "b" * 64, "a" * 64),
            )
            cursor.execute(
                "INSERT INTO iwiki.specification_projection_state "
                "(iwiki_id, domain_id, markdown_revision, projection_revision, "
                "scenario_count, binding_count) VALUES "
                "('wiki-a', %s, 'markdown-1', 'projection-1', 1, 1)",
                (domain_id,),
            )

    role, password = create_runtime_role(auth_store.dsn, prefix="spec-readonly")
    try:
        provision_runtime_grant(
            auth_store.dsn,
            principal=role,
            iwiki_id="wiki-a",
            read_domains=["docs"],
            write_domains=[],
            runtime="direct",
        )
        values = conninfo_to_dict(auth_store.dsn)
        runtime_dsn = make_conninfo(
            **{**values, "user": role, "password": password}
        )
        with psycopg.connect(runtime_dsn) as connection:
            with connection.cursor() as cursor:
                for table in (
                    "specification_scenarios",
                    "specification_bindings",
                    "specification_evidence",
                    "specification_projection_state",
                ):
                    cursor.execute(f"SELECT count(*) FROM iwiki.{table}")
                    assert cursor.fetchone() == (1,)
                    cursor.execute(f"DELETE FROM iwiki.{table}")
                    assert cursor.rowcount == 0
        with psycopg.connect(auth_store.dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT "
                    "(SELECT count(*) FROM iwiki.specification_scenarios), "
                    "(SELECT count(*) FROM iwiki.specification_bindings), "
                    "(SELECT count(*) FROM iwiki.specification_evidence), "
                    "(SELECT count(*) FROM iwiki.specification_projection_state)"
                )
                assert cursor.fetchone() == (1, 1, 1, 1)
    finally:
        drop_runtime_role(auth_store.dsn, role)


def test_bearer_boundary_returns_safe_401_and_403(auth_store):
    from iwiki_mcp.postgres.auth import (
        AccessError,
        authenticate_bearer,
        authorize_domains,
    )

    created = auth_store.create_token(
        "wiki-a", "alice", read_domains=["docs"], write_domains=[]
    )
    token = created["token"]
    for header in (None, "", "Basic opaque", "Bearer", "Bearer invalid"):
        with pytest.raises(AccessError) as caught:
            authenticate_bearer(auth_store, header)
        assert caught.value.status_code == 401
        assert token not in str(caught.value)
        assert "wiki-a" not in str(caught.value)

    context = authenticate_bearer(auth_store, f"Bearer {token}")
    with pytest.raises(AccessError) as caught:
        authorize_domains(context, read_domains=("private",))
    assert caught.value.status_code == 403
    assert str(caught.value) == "access denied"
    with pytest.raises(AccessError) as caught:
        authorize_domains(context, write_domains=("docs",))
    assert caught.value.status_code == 403

    auth_store.revoke_token(created["token_id"])
    with pytest.raises(AccessError) as caught:
        authenticate_bearer(auth_store, f"Bearer {token}")
    assert caught.value.status_code == 401


def test_provision_domain_and_grant_ops_reject_disabled_wiki_and_lost_capability(
    auth_store,
):
    from iwiki_mcp.postgres.auth import AccessError

    created, context = _provisioner(auth_store, owner="disable-check")
    auth_store.provision_domain(context, "owned-before-disable")
    managed_context = auth_store.authenticate(created["token"])
    target = auth_store.create_token(
        "wiki-a", "target-disable", read_domains=["docs"], write_domains=[]
    )

    auth_store.set_wiki_active("wiki-a", False)
    try:
        with pytest.raises(AccessError) as exc:
            auth_store.provision_domain(managed_context, "created-while-disabled")
        assert exc.value.status_code == 403
        assert exc.value.reason is None
        assert _domain_authority_rows(auth_store, "created-while-disabled") == []

        with pytest.raises(AccessError):
            auth_store.list_domain_grants(
                managed_context, "owned-before-disable"
            )
        with pytest.raises(AccessError):
            auth_store.set_domain_grant(
                managed_context,
                "owned-before-disable",
                target["token_id"],
                can_read=True,
                can_write=False,
            )
        with pytest.raises(AccessError):
            auth_store.revoke_domain_grant(
                managed_context,
                "owned-before-disable",
                target["token_id"],
            )
    finally:
        auth_store.set_wiki_active("wiki-a", True)

    auth_store.set_create_domain("wiki-a", created["token_id"], False)
    with pytest.raises(AccessError) as lost_cap:
        auth_store.provision_domain(managed_context, "after-capability-loss")
    assert lost_cap.value.status_code == 403
    assert lost_cap.value.reason == "domain_creation_not_allowed"


def test_direct_runtime_principal_has_no_token_or_domain_creation_privileges(
    auth_store,
):
    import psycopg

    from iwiki_mcp.postgres.store import provision_runtime_grant
    from tests.postgres.conftest import create_runtime_role, drop_runtime_role

    direct_role, _direct_pw = create_runtime_role(auth_store.dsn, prefix="direct_priv")
    hosted_role, _hosted_pw = create_runtime_role(auth_store.dsn, prefix="hosted_priv")
    try:
        provision_runtime_grant(
            auth_store.dsn,
            principal=hosted_role,
            iwiki_id="wiki-a",
            read_domains=["docs"],
            write_domains=["docs"],
            runtime="hosted",
        )
        provision_runtime_grant(
            auth_store.dsn,
            principal=direct_role,
            iwiki_id="wiki-a",
            read_domains=["docs"],
            write_domains=["docs"],
            runtime="direct",
        )
        with psycopg.connect(auth_store.dsn) as connection:
            with connection.cursor() as cursor:
                for table in (
                    "iwiki.tokens",
                    "iwiki.token_domain_grants",
                    "iwiki.token_domain_management_grants",
                ):
                    for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                        cursor.execute(
                            "SELECT has_table_privilege(%s, %s, %s)",
                            (direct_role, table, priv),
                        )
                        assert cursor.fetchone() == (False,), (table, priv)
                cursor.execute(
                    "SELECT has_column_privilege(%s, 'iwiki.tokens', "
                    "'last_used_at', 'UPDATE')",
                    (direct_role,),
                )
                assert cursor.fetchone() == (False,)
                cursor.execute(
                    "SELECT has_function_privilege(%s, "
                    "'iwiki.create_domain_for_principal(text,text)', 'EXECUTE')",
                    (direct_role,),
                )
                assert cursor.fetchone() == (False,)

                # Hosted role retains required auth & domain-creation privileges.
                cursor.execute(
                    "SELECT has_table_privilege(%s, 'iwiki.tokens', 'SELECT'), "
                    "has_column_privilege(%s, 'iwiki.tokens', 'last_used_at', 'UPDATE'), "
                    "has_table_privilege(%s, 'iwiki.token_domain_grants', 'INSERT'), "
                    "has_table_privilege(%s, 'iwiki.token_domain_management_grants', 'INSERT'), "
                    "has_function_privilege(%s, "
                    "'iwiki.create_domain_for_principal(text,text)', 'EXECUTE')",
                    (hosted_role,) * 5,
                )
                assert cursor.fetchone() == (True, True, True, True, True)

        # Cross-wiki runtime mismatch must be rejected in both replace and
        # additive modes so role-global SQL privileges cannot be revoked from a
        # live hosted role or granted to a direct role.
        with pytest.raises(ValueError, match="runtime differs"):
            provision_runtime_grant(
                auth_store.dsn,
                principal=hosted_role,
                iwiki_id="wiki-b",
                read_domains=["docs"],
                write_domains=["docs"],
                runtime="direct",
            )
        with pytest.raises(ValueError, match="runtime differs"):
            provision_runtime_grant(
                auth_store.dsn,
                principal=direct_role,
                iwiki_id="wiki-b",
                read_domains=["docs"],
                write_domains=["docs"],
                runtime="hosted",
            )
        with pytest.raises(ValueError, match="runtime differs"):
            provision_runtime_grant(
                auth_store.dsn,
                principal=direct_role,
                iwiki_id="wiki-b",
                read_domains=["docs"],
                write_domains=["docs"],
                runtime="hosted",
                additive=True,
            )

        with psycopg.connect(auth_store.dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT has_table_privilege(%s, 'iwiki.tokens', 'SELECT'), "
                    "has_table_privilege(%s, 'iwiki.tokens', 'SELECT')",
                    (hosted_role, direct_role),
                )
                assert cursor.fetchone() == (True, False)

        # Single-wiki role conversion (additive=False) still succeeds and
        # revokes hosted-only SQL privileges when switched to direct.
        provision_runtime_grant(
            auth_store.dsn,
            principal=hosted_role,
            iwiki_id="wiki-a",
            read_domains=["docs"],
            write_domains=["docs"],
            runtime="direct",
            additive=False,
        )
        with psycopg.connect(auth_store.dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT has_table_privilege(%s, 'iwiki.tokens', 'SELECT'), "
                    "has_function_privilege(%s, "
                    "'iwiki.create_domain_for_principal(text,text)', 'EXECUTE')",
                    (hosted_role, hosted_role),
                )
                assert cursor.fetchone() == (False, False)
    finally:
        drop_runtime_role(auth_store.dsn, direct_role)
        drop_runtime_role(auth_store.dsn, hosted_role)
