from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SCHEMA_PATH = _REPO_ROOT / "docs" / "hub" / "schema" / "hub_v1.sql"

# Tabelas canônicas ADR-0002 / hub_v1.sql — usadas no smoke de bootstrap.
HUB_TABLES: tuple[str, ...] = (
    "quotes",
    "quote_items",
    "quote_templates",
    "quote_module_templates",
    "quote_proposal_templates",
    "quote_versions",
    "quote_ticket_replies",
    "billing_runs",
    "billing_items",
    "billing_artifacts",
    "webhook_outbox",
)


class HubDatabase:
    """SQLite SoT do hub (quotes/billing/outbox). Sem CRUD de negócio neste módulo."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        schema_path: str | Path | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.schema_path = Path(schema_path) if schema_path else DEFAULT_SCHEMA_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """Conexão com FK ON + commit/rollback. CRUD de negócio fica em módulos (ex. quotes)."""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self.connect() as conn:
            yield conn

    def _schema_applied(self, conn: sqlite3.Connection) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'quotes' LIMIT 1"
        ).fetchone()
        return row is not None

    def _init_schema(self) -> None:
        if not self.schema_path.is_file():
            raise FileNotFoundError(f"Schema hub não encontrado: {self.schema_path}")

        with self._connect() as conn:
            if not self._schema_applied(conn):
                sql = self.schema_path.read_text(encoding="utf-8")
                conn.executescript(sql)
            self._migrate_quotes_columns(conn)
            self._migrate_relax_section_checks(conn)
            self._migrate_quote_items_columns(conn)
            self._migrate_quote_module_templates(conn)
            self._migrate_quote_module_template_columns(conn)
            self._migrate_quote_proposal_templates(conn)
            self._migrate_quote_versions(conn)
            self._migrate_quote_ticket_replies(conn)
            self._migrate_billing_columns(conn)
            self._migrate_repair_stale_quote_fks(conn)

    def _migrate_quotes_columns(self, conn: sqlite3.Connection) -> None:
        """ALTER TABLE idempotente para colunas novas em DBs já bootstrapados."""
        existing = {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(quotes)").fetchall()
        }
        additions = (
            ("implant_labor_hours", "REAL"),
            ("implant_labor_hourly_rate", "REAL"),
            ("monthly_labor_hours", "REAL"),
            ("monthly_labor_hourly_rate", "REAL"),
            ("modules_json", "TEXT"),
            ("active_quote_version_id", "INTEGER"),
            ("current_version_number", "INTEGER"),
            ("monthly_draft_json", "TEXT"),
            ("client_email", "TEXT"),
            ("extra_recipients", "TEXT"),
            ("notes", "TEXT"),
            ("title", "TEXT"),
            ("internal_notes", "TEXT"),
            ("contact_name", "TEXT"),
            ("contact_email", "TEXT"),
            ("contact_phone", "TEXT"),
            ("recipient_name", "TEXT"),
            ("recipient_tiflux_id", "INTEGER"),
            ("analyst_hourly_cost", "REAL"),
            ("implementation_hours", "REAL"),
            ("ticket_link_status", "TEXT"),
            ("ticket_link_checked_at", "TEXT"),
            ("ticket_link_catalog", "TEXT"),
            ("ticket_link_snapshot_json", "TEXT"),
            ("ticket_activity_at", "TEXT"),
            ("ticket_activity_fingerprint", "TEXT"),
            ("tiflux_sent_applied_at", "TEXT"),
            ("last_submit_subject", "TEXT"),
            ("last_submit_message", "TEXT"),
        )
        for name, col_type in additions:
            if name not in existing:
                conn.execute(f"ALTER TABLE quotes ADD COLUMN {name} {col_type}")
                existing.add(name)
        if "tiflux_ticket_number" in existing and "ticket_link_status" in existing:
            conn.execute(
                """
                UPDATE quotes
                SET ticket_link_status = 'novo'
                WHERE tiflux_ticket_number IS NOT NULL
                  AND TRIM(tiflux_ticket_number) != ''
                  AND ticket_link_status IS NULL
                """
            )

    def _table_fk_targets_missing_parent(self, conn: sqlite3.Connection, table: str) -> bool:
        """True se algum FK aponta para tabela que não existe (ex.: quotes__old_status)."""
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        if exists is None:
            return False
        parents = {
            str(row[2])
            for row in conn.execute(f"PRAGMA foreign_key_list({table})").fetchall()
        }
        if not parents:
            return False
        existing = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        return any(parent not in existing for parent in parents)

    def _rebuild_table_copy(
        self,
        conn: sqlite3.Connection,
        *,
        table: str,
        create_sql: str,
        extra_indexes: tuple[str, ...] = (),
    ) -> None:
        """Copia colunas comuns para DDL nova (FK corrigida). FK OFF no caller."""
        cols = [str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]
        if not cols:
            return
        tmp = f"{table}__fkfix"
        ddl = create_sql.replace(f"CREATE TABLE {table}", f"CREATE TABLE {tmp}", 1)
        conn.executescript(ddl)
        new_cols = [str(row[1]) for row in conn.execute(f"PRAGMA table_info({tmp})").fetchall()]
        shared = [c for c in cols if c in new_cols]
        col_csv = ", ".join(shared)
        conn.execute(f"INSERT INTO {tmp} ({col_csv}) SELECT {col_csv} FROM {table}")
        conn.execute(f"DROP TABLE {table}")
        conn.execute(f"ALTER TABLE {tmp} RENAME TO {table}")
        has_seq = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_sequence'"
        ).fetchone()
        if has_seq is not None:
            conn.execute("DELETE FROM sqlite_sequence WHERE name = ?", (table,))
            max_row = conn.execute(f"SELECT MAX(id) FROM {table}").fetchone()
            max_id = int(max_row[0] or 0) if max_row is not None else 0
            if max_id > 0:
                conn.execute(
                    "INSERT INTO sqlite_sequence(name, seq) VALUES (?, ?)",
                    (table, max_id),
                )
        for idx_sql in extra_indexes:
            conn.execute(idx_sql)

    def _migrate_repair_stale_quote_fks(self, conn: sqlite3.Connection) -> None:
        """SQLite ALTER em quotes deixa filhos com REFERENCES quotes__old_status."""
        items_broken = self._table_fk_targets_missing_parent(conn, "quote_items")
        tokens_exist = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'quote_acceptance_tokens'"
        ).fetchone()
        tokens_broken = bool(tokens_exist) and self._table_fk_targets_missing_parent(
            conn, "quote_acceptance_tokens"
        )
        if not items_broken and not tokens_broken:
            return
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            if items_broken:
                self._rebuild_table_copy(
                    conn,
                    table="quote_items",
                    create_sql="""
                    CREATE TABLE quote_items (
                        id              INTEGER PRIMARY KEY AUTOINCREMENT,
                        quote_id        INTEGER NOT NULL
                                        REFERENCES quotes (id) ON DELETE CASCADE,
                        section         TEXT    NOT NULL,
                        name            TEXT    NOT NULL,
                        qty             REAL    NOT NULL DEFAULT 1,
                        unit_value      REAL    NOT NULL DEFAULT 0,
                        total_value     REAL    NOT NULL,
                        template_key    TEXT,
                        vhsys_product_id INTEGER,
                        unit_cost       REAL,
                        margin_kind     TEXT,
                        sort_order      INTEGER NOT NULL DEFAULT 0
                    );
                    """,
                    extra_indexes=(
                        "CREATE INDEX IF NOT EXISTS idx_quote_items_quote_section_sort "
                        "ON quote_items (quote_id, section, sort_order)",
                    ),
                )
            if tokens_broken:
                self._rebuild_table_copy(
                    conn,
                    table="quote_acceptance_tokens",
                    create_sql="""
                    CREATE TABLE quote_acceptance_tokens (
                        id          INTEGER PRIMARY KEY AUTOINCREMENT,
                        quote_id    INTEGER NOT NULL
                                    REFERENCES quotes (id) ON DELETE CASCADE,
                        token_hash  TEXT    NOT NULL UNIQUE,
                        expires_at  TEXT    NOT NULL,
                        consumed_at TEXT,
                        created_by  INTEGER,
                        created_at  TEXT    NOT NULL
                    );
                    """,
                )
        finally:
            conn.execute("PRAGMA foreign_keys = ON")

    def _migrate_quote_items_columns(self, conn: sqlite3.Connection) -> None:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'quote_items'"
        ).fetchone()
        if exists is None:
            return
        existing = {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(quote_items)").fetchall()
        }
        if "vhsys_product_id" not in existing:
            conn.execute("ALTER TABLE quote_items ADD COLUMN vhsys_product_id INTEGER")
        if "unit_cost" not in existing:
            conn.execute("ALTER TABLE quote_items ADD COLUMN unit_cost REAL")
        if "margin_kind" not in existing:
            conn.execute("ALTER TABLE quote_items ADD COLUMN margin_kind TEXT")

    def _migrate_quote_ticket_replies(self, conn: sqlite3.Connection) -> None:
        """Cria quote_ticket_replies em DBs já bootstrapados (idempotente)."""
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'quote_ticket_replies'"
        ).fetchone()
        if row is not None:
            return
        conn.execute(
            """
            CREATE TABLE quote_ticket_replies (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                quote_id        INTEGER NOT NULL
                                REFERENCES quotes (id) ON DELETE CASCADE,
                ticket_number   TEXT    NOT NULL,
                answer_id       TEXT,
                actor_email     TEXT,
                created_at      TEXT    NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX idx_quote_ticket_replies_quote
                ON quote_ticket_replies (quote_id, id)
            """
        )

    def _migrate_quote_versions(self, conn: sqlite3.Connection) -> None:
        """Cria quote_versions em DBs já bootstrapados (idempotente)."""
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'quote_versions'"
        ).fetchone()
        if row is None:
            conn.executescript(
                """
                CREATE TABLE quote_versions (
                    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
                    quote_id                INTEGER NOT NULL
                                            REFERENCES quotes (id) ON DELETE CASCADE,
                    version_number         INTEGER NOT NULL,
                    snapshot_modules_json  TEXT NOT NULL,
                    snapshot_items_json    TEXT NOT NULL,
                    snapshot_notes         TEXT,
                    snapshot_monthly_json TEXT,
                    snapshot_margin_json  TEXT,
                    pdf_path                TEXT,
                    created_at              TEXT NOT NULL,
                    updated_at              TEXT NOT NULL,
                    UNIQUE (quote_id, version_number)
                );
                CREATE INDEX idx_quote_versions_quote_id ON quote_versions (quote_id);
                """
            )
            return
        existing = {
            str(col[1])
            for col in conn.execute("PRAGMA table_info(quote_versions)").fetchall()
        }
        if "version_number" not in existing:
            conn.executescript(
                """
                CREATE TABLE quote_versions__new (
                    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
                    quote_id                INTEGER NOT NULL
                                            REFERENCES quotes (id) ON DELETE CASCADE,
                    version_number         INTEGER NOT NULL,
                    snapshot_modules_json  TEXT NOT NULL,
                    snapshot_items_json    TEXT NOT NULL,
                    snapshot_notes         TEXT,
                    snapshot_monthly_json TEXT,
                    snapshot_margin_json  TEXT,
                    pdf_path                TEXT,
                    created_at              TEXT NOT NULL,
                    updated_at              TEXT NOT NULL,
                    UNIQUE (quote_id, version_number)
                );
                """
            )
            if "version" in existing:
                conn.execute(
                    """
                    INSERT INTO quote_versions__new (
                        id, quote_id, version_number,
                        snapshot_modules_json, snapshot_items_json,
                        snapshot_notes, snapshot_monthly_json, snapshot_margin_json,
                        pdf_path, created_at, updated_at
                    )
                    SELECT
                        id, quote_id, version,
                        '[]', '[]',
                        NULL, NULL,
                        snapshot_margin_json,
                        NULL, created_at, created_at
                    FROM quote_versions
                    """
                )
            conn.executescript(
                """
                DROP TABLE quote_versions;
                ALTER TABLE quote_versions__new RENAME TO quote_versions;
                CREATE INDEX IF NOT EXISTS idx_quote_versions_quote_id
                    ON quote_versions (quote_id);
                """
            )
            return
        if "snapshot_margin_json" not in existing:
            conn.execute("ALTER TABLE quote_versions ADD COLUMN snapshot_margin_json TEXT")

    def _migrate_relax_section_checks(self, conn: sqlite3.Connection) -> None:
        """Recria quote_items / quote_templates sem CHECK binário de section."""
        for table in ("quote_items", "quote_templates"):
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()
            if row is None:
                continue
            ddl = str(row[0] or "")
            if "CHECK (section IN ('implantacao', 'mensalidade'))" not in ddl:
                continue
            if table == "quote_items":
                conn.executescript(
                    """
                    CREATE TABLE quote_items__new (
                        id              INTEGER PRIMARY KEY AUTOINCREMENT,
                        quote_id        INTEGER NOT NULL
                                        REFERENCES quotes (id) ON DELETE CASCADE,
                        section         TEXT    NOT NULL,
                        name            TEXT    NOT NULL,
                        qty             REAL    NOT NULL DEFAULT 1,
                        unit_value      REAL    NOT NULL DEFAULT 0,
                        total_value     REAL    NOT NULL,
                        template_key    TEXT,
                        sort_order      INTEGER NOT NULL DEFAULT 0
                    );
                    INSERT INTO quote_items__new
                        SELECT id, quote_id, section, name, qty, unit_value,
                               total_value, template_key, sort_order
                        FROM quote_items;
                    DROP TABLE quote_items;
                    ALTER TABLE quote_items__new RENAME TO quote_items;
                    CREATE INDEX IF NOT EXISTS idx_quote_items_quote_section_sort
                        ON quote_items (quote_id, section, sort_order);
                    """
                )
            else:
                conn.executescript(
                    """
                    CREATE TABLE quote_templates__new (
                        id          INTEGER PRIMARY KEY AUTOINCREMENT,
                        key         TEXT    NOT NULL UNIQUE,
                        name        TEXT    NOT NULL,
                        section     TEXT    NOT NULL,
                        lines_json  TEXT    NOT NULL,
                        created_at  TEXT    NOT NULL
                    );
                    INSERT INTO quote_templates__new
                        SELECT id, key, name, section, lines_json, created_at
                        FROM quote_templates;
                    DROP TABLE quote_templates;
                    ALTER TABLE quote_templates__new RENAME TO quote_templates;
                    """
                )

    def _migrate_quote_module_templates(self, conn: sqlite3.Connection) -> None:
        """Cria quote_module_templates em DBs já bootstrapados (idempotente)."""
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'quote_module_templates'"
        ).fetchone()
        if row is not None:
            return
        conn.executescript(
            """
            CREATE TABLE quote_module_templates (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                key         TEXT    NOT NULL UNIQUE,
                name        TEXT    NOT NULL,
                title       TEXT    NOT NULL,
                show_labor  INTEGER NOT NULL DEFAULT 0
                            CHECK (show_labor IN (0, 1)),
                notes           TEXT,
                billed_by_name  TEXT,
                lines_json  TEXT    NOT NULL,
                created_at  TEXT    NOT NULL
            );
            """
        )

    def _migrate_quote_module_template_columns(self, conn: sqlite3.Connection) -> None:
        """ALTER TABLE idempotente — defaults de observação / faturado por na biblioteca."""
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'quote_module_templates'"
        ).fetchone()
        if exists is None:
            return
        existing = {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(quote_module_templates)").fetchall()
        }
        for name, col_type in (
            ("notes", "TEXT"),
            ("billed_by_name", "TEXT"),
            ("billed_by_cnpj", "TEXT"),
            ("simplified", "INTEGER NOT NULL DEFAULT 0"),
            ("display_name", "TEXT"),
            ("is_mensalidade", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if name not in existing:
                conn.execute(f"ALTER TABLE quote_module_templates ADD COLUMN {name} {col_type}")

    def _migrate_quote_proposal_templates(self, conn: sqlite3.Connection) -> None:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'quote_proposal_templates'"
        ).fetchone()
        if row is not None:
            return
        conn.executescript(
            """
            CREATE TABLE quote_proposal_templates (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                name          TEXT    NOT NULL,
                modules_json  TEXT    NOT NULL,
                items_json    TEXT    NOT NULL,
                created_at    TEXT    NOT NULL,
                updated_at    TEXT    NOT NULL
            );
            """
        )

    def _migrate_billing_columns(self, conn: sqlite3.Connection) -> None:
        """ALTER TABLE idempotente — desconto em billing_runs."""
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'billing_runs'"
        ).fetchone()
        if exists is None:
            return
        existing = {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(billing_runs)").fetchall()
        }
        for name, col_type in (
            ("discount_pct", "REAL"),
            ("discount_value", "REAL"),
        ):
            if name not in existing:
                conn.execute(f"ALTER TABLE billing_runs ADD COLUMN {name} {col_type}")

    def list_tables(self) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
                ORDER BY name
                """
            ).fetchall()
        return [str(row["name"]) for row in rows]

    def foreign_keys_enabled(self) -> bool:
        with self._connect() as conn:
            row = conn.execute("PRAGMA foreign_keys").fetchone()
        return bool(row[0]) if row is not None else False
