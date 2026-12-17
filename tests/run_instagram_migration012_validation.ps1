# Validate the reviewed migration in one rollback-only PostgreSQL transaction.
[CmdletBinding()]
param([switch]$ValidateOnly)

$ErrorActionPreference = 'Stop'
$Project = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Project '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw 'Project virtual environment missing.'
}
$Mode = if ($ValidateOnly) { 'offline' } else { 'postgres' }
$Runner = @'
import hashlib
import logging
import os
import platform
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from uuid import uuid4

ROOT = Path(sys.argv[1]).resolve()
OFFLINE = sys.argv[2] == "offline"
DB = "instagram_migration011_test"
ROLE = "instagram_test_runner"
HOST = "127.0.0.1"
SCHEMA = "test_instagram012_" + uuid4().hex
JOB = "instagram_video_jobs"
KEY = "uq_posts_instagram_video_job_binding"
stage = "initialization"
platform.uname()
logging.disable(logging.CRITICAL)
url = None if OFFLINE else os.environ.get("INSTAGRAM_ACCOUNT_TEST_DATABASE_URL")
for key in list(os.environ):
    if key.upper() not in {"SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATH", "PATHEXT",
                            "TEMP", "TMP", "PROGRAMFILES", "PROGRAMDATA", "PROCESSOR_ARCHITECTURE"}:
        del os.environ[key]
os.environ["PYTHON_DOTENV_DISABLED"] = "1"

def guard(event, args):
    if event == "open" and ".env" in str(args[0]).lower():
        raise RuntimeError("Configuration file blocked")
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto", "urllib.Request",
                 "subprocess.Popen", "os.system"}:
        raise RuntimeError("External I/O blocked")

sys.addaudithook(guard)

def require(condition):
    if not condition:
        raise RuntimeError("Validation failed")

def migration():
    source = (ROOT / "migrations/postgres/012_add_instagram_video_jobs.sql").read_text(encoding="utf-8")
    # Pin the complete reviewed SQL, normalizing only platform line endings.
    # A new revision requires review before this script will execute it.
    require(hashlib.sha256(source.encode()).hexdigest() ==
            "23628d4a3ac6f02c4d4fbcc42c64ad8cb149738d695590a70385b94139108c8a")
    statements = [s.strip() for s in source.split(";") if s.strip()]
    require(len(statements) == 5 and statements[0] == "BEGIN" and statements[-1] == "COMMIT")
    result = []
    for sql, count in zip(statements[1:-1], (1, 4, 1)):
        require(sql.count("public.") == count)
        mapped = sql.replace("public.", SCHEMA + ".")
        require("public." not in mapped.lower())
        result.append(mapped)
    return result

def baseline():
    # Clone only the 011-era dependency graph. Do not create the 012 table
    # or its referenced unique constraint through SQLAlchemy.
    meta = sa.MetaData()
    for model in (m.User, m.FacebookPageCredential, m.MediaAsset, m.InstagramBusinessConnection,
                  m.InstagramBusinessConnectionPermission, m.InstagramAccountCredential, m.Post):
        model.__table__.to_metadata(meta)
    posts = meta.tables["posts"]
    unique = next(c for c in posts.constraints if c.name == KEY)
    posts.constraints.remove(unique)
    require(JOB not in meta.tables)
    return meta, [c.name for c in unique.columns]

def connect():
    global stage
    stage = "process URL / loopback / database / restricted role"
    require(url)
    target = sa.engine.make_url(url)
    require(target.drivername == "postgresql+psycopg" and target.database == DB
            and target.username == ROLE and target.password and not target.query
            and target.host == HOST and target.port == 5432)
    stage = "restricted PostgreSQL connection"
    # Only the password comes from the validated URL. No service, options or
    # alternate host supplied by the environment or query string is accepted.
    return psycopg.connect(
        host=HOST, hostaddr=HOST, port=5432, dbname=DB, user=ROLE, password=target.password,
        connect_timeout=5, options="-c search_path=pg_catalog -c lock_timeout=3000 "
        "-c statement_timeout=15000 -c idle_in_transaction_session_timeout=30000",
    )

def preflight(conn):
    global stage
    stage = "server identity and privilege metadata"
    conn.exec_driver_sql("SET TRANSACTION READ ONLY")
    row = conn.exec_driver_sql("""
        SELECT current_database(), current_user, session_user,
               host(inet_server_addr()), inet_server_port(),
               has_database_privilege(current_user, current_database(), 'CONNECT')
               AND has_database_privilege(current_user, current_database(), 'CREATE')
               AND NOT has_database_privilege(current_user, 'Social media', 'CONNECT')
               AND NOT EXISTS (
                   SELECT FROM pg_roles r
                   WHERE pg_has_role(current_user, r.oid, 'MEMBER')
                     AND (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication
                          OR r.rolbypassrls OR left(r.rolname, 3) = 'pg_')
               )
    """).one()
    require(tuple(row) == (DB, ROLE, ROLE, HOST, 5432, True))
    require(absent(conn))
    conn.rollback()
    print("PASS  Identity, restricted privileges and application CONNECT denial")

def absent(conn):
    return conn.exec_driver_sql(
        "SELECT NOT EXISTS (SELECT FROM pg_namespace WHERE nspname = %s)", (SCHEMA,)
    ).scalar_one()

def seed(conn, meta):
    tables = meta.tables
    owners = [str(uuid4()), str(uuid4())]
    assets = [str(uuid4()) for _ in range(4)]
    for i, owner in enumerate(owners):
        conn.execute(tables["users"].insert().values(id=owner))
        link = str(uuid4())
        conn.execute(tables["instagram_business_connections"].insert().values(
            id=link, internal_user_id=owner, client_business_id=str(400+i), config_id="501",
            encrypted_system_user_token=b"synthetic", token_expiry_kind="never"))
        for account in (("101", "102") if i == 0 else ("201",)):
            conn.execute(tables["instagram_account_credentials"].insert().values(
                internal_user_id=owner, instagram_user_id=account, business_connection_id=link))
    for i, asset in enumerate(assets):
        conn.execute(tables["media_assets"].insert().values(
            id=asset, owner_user_id=owners[int(i == 1)], storage_key=uuid4().hex + ".mp4",
            media_type="reel" if i == 3 else "video", mime_type="video/mp4",
            file_size=2048, sha256_hex="a"*64))
    posts = tables["posts"]
    for i in range(4):
        conn.execute(posts.insert().values(
            id=i+1, owner_user_id=owners[int(i == 1)], platform="instagram",
            instagram_account_id="201" if i == 1 else "101", media_asset_id=assets[i],
            media_type="reel" if i == 3 else "video", caption="sample", status="pending"))
    conn.execute(posts.insert().values(id=5, owner_user_id=owners[0], platform="instagram",
                 media_type="image", instagram_account_id="101", status="published",
                 instagram_media_id="photo", instagram_permalink="https://example.com/photo"))
    conn.execute(posts.insert().values(id=6, owner_user_id=owners[1], platform="facebook",
                 media_type="image", status="published", facebook_post_id="fb-photo"))
    conn.execute(posts.insert().values(id=7, media_type="unknown", caption="legacy"))
    return owners, assets

def snapshot(conn):
    return conn.exec_driver_sql(f"SELECT * FROM {SCHEMA}.posts ORDER BY id").all()

def catalog(conn, meta, key_columns):
    global stage
    stage = "post binding and job keys"
    inspector = sa.inspect(conn)
    uniques = inspector.get_unique_constraints("posts", schema=SCHEMA)
    require(any(u["name"] == KEY and u["column_names"] == key_columns for u in uniques))
    require(inspector.get_pk_constraint(JOB, schema=SCHEMA)["constrained_columns"] == ["post_id"])
    require([u["column_names"] for u in inspector.get_unique_constraints(JOB, schema=SCHEMA)]
            == [["capability_hash"]])
    stage = "PostgreSQL indexes"
    indexes = conn.exec_driver_sql("""
        SELECT idx.relname, i.indisunique, i.indisprimary, am.amname,
               i.indisvalid AND i.indisready AND i.indislive AND i.indpred IS NULL
               AND i.indexprs IS NULL,
               ARRAY(SELECT a.attname::text FROM unnest(i.indkey) WITH ORDINALITY k(num, pos)
                     JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=k.num ORDER BY k.pos)
          FROM pg_index i JOIN pg_class idx ON idx.oid=i.indexrelid
          JOIN pg_class t ON t.oid=i.indrelid JOIN pg_namespace n ON n.oid=t.relnamespace
          JOIN pg_am am ON am.oid=idx.relam
         WHERE n.nspname=%s AND (t.relname=%s OR (t.relname='posts' AND idx.relname=%s))
    """, (SCHEMA, JOB, KEY)).all()
    require(len(indexes) == 4 and all(row[3:5] == ("btree", True) for row in indexes))
    require({r[0]: (r[1], r[2], r[5]) for r in indexes} == {
        KEY: (True, False, key_columns),
        JOB + "_pkey": (True, True, ["post_id"]),
        JOB + "_capability_hash_key": (True, False, ["capability_hash"]),
        "ix_instagram_video_due": (False, False, ["state", "due_at"]),
    })
    stage = "model columns, foreign keys and checks"
    # Materialize a separate model oracle only after the real SQL ran.
    # CREATE TABLE alone avoids creating a second named due index.
    expected = m.InstagramVideoJob.__table__.to_metadata(meta, name="model_job")
    conn.execute(sa.schema.CreateTable(expected))
    def signature(table):
        relation = SCHEMA + "." + table
        columns = conn.exec_driver_sql("""
            SELECT a.attname, format_type(a.atttypid,a.atttypmod), a.attnotnull,
                   pg_get_expr(d.adbin,d.adrelid)
              FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum
             WHERE a.attrelid=to_regclass(%s) AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum
        """, (relation,)).all()
        constraints = conn.exec_driver_sql("""
            SELECT conname, contype, convalidated, pg_get_constraintdef(oid)
              FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype IN ('f','c')
             ORDER BY conname
        """, (relation,)).all()
        require(len(constraints) == 11 and all(row[2] for row in constraints))
        return columns, constraints
    require(signature(JOB) == signature("model_job"))
    print("PASS  Model columns, 3 foreign keys, 8 checks, primary/unique keys and 4 indexes")

def exercise(conn, owners, assets):
    global stage
    stage = "ORM video and Reel inserts"
    model = m.InstagramVideoJob
    now = datetime.now(timezone.utc)
    def values(i):
        return dict(post_id=i, owner_user_id=owners[int(i == 2)],
                    account_id="201" if i == 2 else "101", asset_id=assets[i-1],
                    media_type="reel" if i == 4 else "video", binding="b"*64,
                    state="queued", generation=1, due_at=now, created_at=now, updated_at=now)
    with Session(conn, join_transaction_mode="create_savepoint") as session:
        session.add_all([model(**values(1)), model(**values(4))])
        session.flush()
        session.expire_all()
        require(session.get(model, 1).platform == "instagram")
        require(session.get(model, 4).media_type == "reel")
        session.commit()  # releases only the session savepoint

    def reject(label, statement, code, constraint=None):
        global stage
        stage = "rejection: " + label

        try:
            with conn.begin_nested():
                result = conn.execute(statement)
                print(f"DEBUG {label}: affected_rows={result.rowcount}")
                raise RuntimeError("Unexpected success")

        except sa.exc.IntegrityError as exc:
            actual_code = exc.orig.sqlstate
            actual_constraint = exc.orig.diag.constraint_name

            print(f"DEBUG {label}: SQLSTATE={actual_code}, constraint={actual_constraint}, expected={constraint}")

            require(actual_code == code)

            if constraint:
                require(actual_constraint == constraint)


    job = model.__table__
    change = job.update().where(job.c.post_id == 1)
    for label, data in [
        ("foreign post", dict(post_id=2)),
        ("foreign owner", dict(owner_user_id=owners[1], account_id="201", asset_id=assets[1])),
        ("foreign account", dict(account_id="201")), ("foreign asset", dict(asset_id=assets[1])),
        ("other owned account", dict(account_id="102")), ("other owned asset", dict(asset_id=assets[2])),
        ("wrong asset type", dict(media_type="reel")), ("legacy post", dict(post_id=7)),
    ]:
        reject(label, change.values(**data), "23503")
    posts = m.Post.__table__
    reject("post reassignment", posts.update().where(posts.c.id == 1).values(
        instagram_account_id="102"), "23001", "fk_instagram_video_post")
    reject("duplicate job", job.insert().values(**values(1)), "23505")
    for name, data in [
        ("platform", dict(platform="facebook")), ("account", dict(account_id="")),
        ("type", dict(media_type="image")), ("generation", dict(generation=0)),
        ("state", dict(state="invalid", due_at=None)), ("due", dict(due_at=None)),
        ("capability", dict(state="creating")), ("container", dict(state="publishing")),
    ]:
        reject(name, change.values(**data), "23514", "ck_instagram_video_" + name)
    stage = "capability uniqueness"
    active = dict(state="creating", capability_hash="c"*64, expires_at=now+timedelta(minutes=5))
    conn.execute(change.values(**active))
    reject("duplicate capability", job.update().where(job.c.post_id == 4).values(**active), "23505")
    print("PASS  ORM writes, ownership, target consistency, all checks and duplicate protection")

def run():
    global stage
    stage = "reviewed migration checksum and schema remap"
    statements = migration()
    stage = "011 baseline compilation"
    meta, key_columns = baseline()
    dialect = postgresql.dialect()
    for table in [*meta.sorted_tables, m.InstagramVideoJob.__table__]:
        require(table.schema is None)
        ddl = str(sa.schema.CreateTable(table).compile(
            dialect=dialect, schema_translate_map={None: SCHEMA}, render_schema_translate=True,
        ))
        require(f"CREATE TABLE {SCHEMA}.{table.name} " in ddl and "public." not in ddl.lower())
        require(all(part.startswith(SCHEMA + ".") for part in ddl.split("REFERENCES ")[1:]))
        if table.name == "posts":
            require(KEY not in ddl)
    require(len(key_columns) == 6 and JOB not in meta.tables)
    if OFFLINE:
        print("PASS  Offline SQL checksum, schema remap, model imports and DDL compilation; no database access")
        return
    engine = sa.create_engine("postgresql+psycopg://", creator=connect, poolclass=sa.pool.NullPool,
                              hide_parameters=True, execution_options={"schema_translate_map": {None: SCHEMA}})
    try:
        with engine.connect() as conn:
            preflight(conn)
            stage = "disposable baseline"
            transaction = conn.begin()
            try:
                conn.execute(sa.schema.CreateSchema(SCHEMA))
                meta.create_all(conn, checkfirst=False)
                owners, assets = seed(conn, meta)
                before = snapshot(conn)
                require(len(before) == 7)
                stage = "migration 012"
                for statement in statements:
                    conn.exec_driver_sql(statement)
                require(snapshot(conn) == before)
                catalog(conn, meta, key_columns)
                exercise(conn, owners, assets)
                stage = "post preservation"
                require(snapshot(conn) == before)
                print("PASS  All 7 original fixture posts unchanged")
            finally:
                previous = stage
                stage = "rollback and schema absence"
                transaction.rollback()
                require(absent(conn))
                conn.rollback()
                print("PASS  Disposable schema rolled back and verified absent")
                stage = previous
    finally:
        engine.dispose()
    print("PASS  Migration 012 validation complete")

try:
    import psycopg
    import sqlalchemy as sa
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.orm import Session, declarative_base
    # models.py needs only Base. Never import database.py, dotenv or the app.
    sys.modules["database"] = ModuleType("database")
    sys.modules["database"].Base = declarative_base()
    sys.path.insert(0, str(ROOT))
    import models as m
    run()
except Exception as exc:
    code = getattr(getattr(exc, "orig", exc), "sqlstate", None)
    suffix = f" SQLSTATE {code}" if code and len(code) == 5 and code.isalnum() else ""
    sys.exit(f"FAIL  {stage} ({type(exc).__name__}){suffix}")
'@

$Runner | & $Python -I -B - $Project $Mode
if ($LASTEXITCODE -ne 0) {
    throw 'Migration 012 validation did not pass.'
}
