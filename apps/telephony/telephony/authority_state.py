"""Dormant, transaction-owned storage for shared authority state."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
from uuid import uuid4

import frappe
from frappe.utils import now_datetime


DOCTYPE = "TELECTRO Authority State"
_ROOT = "authority-root-v1"
_KINDS = frozenset(("Customer Policy", "Participant Address", "Route Identity"))
_MAX_GENERATION = (1 << 63) - 1
_STATE_COLUMNS = "name, scope_kind, scope_key, generation"
_active_root = ContextVar("telectro_authority_root", default=None)
_unfinished_root = ContextVar("telectro_unfinished_authority_root", default=None)


class AuthorityStateUnavailable(frappe.ValidationError):
    pass


class AuthorityRootBusy(AuthorityStateUnavailable):
    """A transient conflict. The enclosing operation must roll back."""


class AuthorityScopeExpired(AuthorityStateUnavailable):
    """The caller no longer has evidence from a live protected transaction."""


@dataclass
class _RootScope:
    database: object
    connection: object
    actor: str
    marker: str
    active: bool = True
    complete: bool = False
    retained: bool = False

    def revoke(self):
        self.active = False
        self.retained = False

    def finish_transaction(self):
        self.complete = True
        if _unfinished_root.get() is self:
            _unfinished_root.set(None)


def _private():
    raise frappe.PermissionError("Authority state is private and server-controlled.")


def authority_state_query(user=None):
    return "1 = 0"


def prevent_authority_state_share(doc, method=None):
    if doc.share_doctype == DOCTYPE:
        _private()


def _validate_root(rows):
    if len(rows) != 1 or tuple(rows[0]) != (_ROOT, "Root", "", 0):
        raise AuthorityStateUnavailable("The authority serialization root is missing or incompatible.")


def _insert_state(name, kind, key, generation):
    # The module's guarded storage operations are the only application writers.
    actor = frappe.session.user
    now = now_datetime()
    frappe.db.sql("""
        INSERT INTO `tabTELECTRO Authority State`
            (name, scope_kind, scope_key, generation, creation, modified, owner, modified_by, docstatus, idx)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 0, 0)
    """, (name, kind, key, generation, now, now, actor, actor))


def install_authority_root():
    """Migration or targeted installation entry. The installer owns the commit."""
    if frappe.session.user != "Administrator" or _active_root.get() is not None:
        _private()
    if frappe.db.sql("""
        SELECT engine FROM information_schema.tables
        WHERE table_schema = DATABASE() AND table_name = 'tabTELECTRO Authority State'
    """) != (("InnoDB",),):
        raise AuthorityStateUnavailable("Authority state requires an installed InnoDB table.")
    if frappe.db.sql("""
        SELECT column_name, non_unique, sub_part FROM information_schema.statistics
        WHERE table_schema = DATABASE() AND table_name = 'tabTELECTRO Authority State'
            AND index_name = 'PRIMARY' ORDER BY seq_in_index
    """) != (("name", 0, None),):
        raise AuthorityStateUnavailable("Authority state requires an exact name primary key.")
    if frappe.db.sql("""
        SELECT data_type, column_type FROM information_schema.columns
        WHERE table_schema = DATABASE() AND table_name = 'tabTELECTRO Authority State'
            AND column_name = 'generation'
    """) not in ((("bigint", "bigint(20)"),), (("bigint", "bigint"),)):
        raise AuthorityStateUnavailable("Authority generations require a signed BIGINT.")

    # Administrative verification also detects a stray second root. The hot path
    # uses the fixed primary key and never scans or inserts into the root scope.
    query = f"""
        SELECT {_STATE_COLUMNS} FROM `tabTELECTRO Authority State`
        WHERE name = %s OR scope_kind = 'Root' FOR UPDATE"""
    roots = frappe.db.sql(query, (_ROOT,))
    if not roots:
        _insert_state(_ROOT, "Root", "", 0)
        roots = frappe.db.sql(query, (_ROOT,))
    _validate_root(roots)


def _require_new_authority_operation():
    """Reject a new receipt/Pending operation before it takes earlier locks."""
    unfinished = _unfinished_root.get()
    db = frappe.local.db
    # Keep this entry guard until after the SQL boundary, including while
    # Frappe's before-commit or before-rollback callbacks are running.
    if _active_root.get() is not None or (
        unfinished is not None and not unfinished.complete and unfinished.database is db
        and unfinished.connection is db._conn
    ):
        raise AuthorityScopeExpired("Start authority work at a fresh transaction boundary.")


def _check_scope_connection(scope):
    if (
        scope is None or not scope.active or scope.complete or frappe.local.db is not scope.database
        or scope.database._conn is not scope.connection or not scope.connection.open
        or frappe.session.user != scope.actor
    ):
        raise AuthorityScopeExpired("A live authority transaction is required.")


def _require_root(*, restore_marker=True):
    scope = _active_root.get()
    _check_scope_connection(scope)
    if scope.database.auto_commit_on_many_writes:
        scope.revoke()
        raise AuthorityScopeExpired("Authority state requires an explicit transaction owner.")
    # A private savepoint lives only in this transaction. Rotating it detects
    # raw COMMIT/ROLLBACK/START TRANSACTION even when the connection is reused.
    try:
        scope.database.release_savepoint(scope.marker)
        if restore_marker:
            scope.database.savepoint(scope.marker)
    except Exception as exc:
        scope.revoke()
        raise AuthorityScopeExpired("The authority transaction is no longer available.") from exc
    return scope


@contextmanager
def _authority_root(*, guest_contact_write=False, retain_for_request=False):
    """Hold the fixed primary-key row in the enclosing business transaction.

    Use the controlled savepoint helper for subunits. The owner must keep DDL,
    unmanaged savepoints and changes to autocommit outside this operation.
    """
    actor = frappe.session.user
    if not actor or (actor == "Guest" and not guest_contact_write):
        _private()
    if _active_root.get() is not None:
        if retain_for_request:
            raise AuthorityScopeExpired("REST authority must begin before the native operation.")
        _require_root()
        yield
        return

    db = frappe.local.db
    if db.auto_commit_on_many_writes:
        raise AuthorityStateUnavailable("Authority state requires an explicit transaction owner.")
    try:
        rows = db.sql(f"""
            SELECT {_STATE_COLUMNS} FROM `tabTELECTRO Authority State` FORCE INDEX (PRIMARY)
            WHERE name = %s FOR UPDATE NOWAIT
        """, (_ROOT,))
    except frappe.QueryTimeoutError as exc:
        raise AuthorityRootBusy("The shared authority root is busy.") from exc
    except Exception as exc:
        if db.is_table_missing(exc) or db.is_missing_column(exc):
            raise AuthorityStateUnavailable("Authority state is not installed or compatible.") from exc
        raise
    _validate_root(rows)
    if db.sql("SELECT @@in_transaction, @@autocommit") != ((1, 0),):
        raise AuthorityStateUnavailable("Authority state requires a caller-owned transaction.")
    scope = _RootScope(db, db._conn, actor, f"ucc_root_{uuid4().hex}", retained=retain_for_request)
    db.savepoint(scope.marker)
    db.before_commit.add(scope.revoke)
    db.before_rollback.add(scope.revoke)
    db.after_commit.add(scope.finish_transaction)
    db.after_rollback.add(scope.finish_transaction)
    _unfinished_root.set(scope)
    token = _active_root.set(scope)
    try:
        yield
    finally:
        scope.active = False
        _active_root.reset(token)


@contextmanager
def _resume_request_root(scope):
    """Reuse a pre-locked REST root only while its original marker is live."""
    if not scope.retained or scope.complete:
        raise AuthorityScopeExpired("The REST authority transaction is no longer available.")
    if _active_root.get() is scope:
        _require_root()
        yield
        return
    if _active_root.get() is not None or scope.active:
        raise AuthorityScopeExpired("A different authority operation is active.")
    scope.active = True
    token = _active_root.set(scope)
    try:
        try:
            _require_root()
        except AuthorityScopeExpired:
            scope.revoke()
            raise
        yield
    finally:
        scope.active = False
        _active_root.reset(token)


@contextmanager
def _authority_savepoint():
    """Roll back a subunit without admitting any evidence from its undone work.

    Generation values are observations, never authorization tokens. Re-read
    scoped generations after rollback before using them in a later subunit.
    """
    scope = _require_root(restore_marker=False)
    name = f"ucc_work_{uuid4().hex}"
    db = scope.database
    # MariaDB releases all later savepoints when an earlier one is released.
    # Place the rotating liveness marker after each controlled work savepoint.
    try:
        db.savepoint(name)
        db.savepoint(scope.marker)
    except Exception:
        scope.revoke()
        raise
    try:
        yield
    except frappe.QueryDeadlockError:
        scope.revoke()
        raise
    except BaseException:
        try:
            _check_scope_connection(scope)
            # The unique work savepoint can only survive in the original
            # transaction. The root was locked before this savepoint existed.
            db.rollback(save_point=name)
            db.release_savepoint(name)
            db.savepoint(scope.marker)
        except BaseException:
            scope.revoke()
            raise
        raise
    else:
        _require_root(restore_marker=False)
        try:
            db.release_savepoint(name)
            db.savepoint(scope.marker)
        except Exception:
            scope.revoke()
            raise


def _scope_name(kind, key):
    if (
        not isinstance(kind, str) or kind not in _KINDS
        or not isinstance(key, str) or not 1 <= len(key) <= 512
        or key != key.strip() or "\x00" in key
    ):
        raise frappe.ValidationError("A valid authority scope kind and exact key are required.")
    # The key is exact UTF-8. The delimiter cannot appear in the fixed kind
    # list, and the generated lowercase ASCII name avoids collation aliases.
    digest = sha256(f"{kind}\x00{key}".encode()).hexdigest()
    return f"authority-scope-v1-{digest}"


def _scope_row(name, kind, key, *, required):
    rows = frappe.db.sql(f"""
        SELECT {_STATE_COLUMNS} FROM `tabTELECTRO Authority State`
        WHERE name = %s FOR UPDATE
    """, (name,))
    if not rows and not required:
        return None
    if not rows or rows[0][:3] != (name, kind, key):
        raise AuthorityStateUnavailable("The authority generation is missing or incompatible.")
    generation = rows[0][3]
    if type(generation) is not int or not 0 < generation <= _MAX_GENERATION:
        raise AuthorityStateUnavailable("The authority generation is invalid.")
    return generation


def _establish_generation(kind, key):
    _require_root()
    name = _scope_name(kind, key)
    if _scope_row(name, kind, key, required=False) is not None:
        raise AuthorityStateUnavailable("This authority generation was already established.")
    _insert_state(name, kind, key, 1)
    return 1


def _read_generation(kind, key):
    _require_root()
    return _scope_row(_scope_name(kind, key), kind, key, required=True)


def _advance_generations(scopes):
    scope = _require_root()
    current = {}
    names = []
    for kind, key in dict.fromkeys(scopes):
        name = _scope_name(kind, key)
        generation = _scope_row(name, kind, key, required=True)
        if generation == _MAX_GENERATION:
            raise AuthorityStateUnavailable("An authority generation has exhausted its capacity.")
        current[kind, key] = generation
        names.append(name)
    if not current:
        return {}
    frappe.db.sql("""
        UPDATE `tabTELECTRO Authority State`
        SET generation = generation + 1, modified = %s, modified_by = %s
        WHERE name IN %s
    """, (now_datetime(), scope.actor, tuple(names)))
    return {identity: generation + 1 for identity, generation in current.items()}


def _record_material_mutation(scopes):
    """Establish first-write scopes and advance existing scopes once.

    A missing scope has never issued a generation. Its first material write
    establishes generation 1, and removal never deletes the generation row.
    The writer owns the savepoint encompassing both business and state writes.
    """
    if not scopes:
        return
    _require_root()
    established = []
    for kind, key in sorted(scopes):
        name = _scope_name(kind, key)
        if _scope_row(name, kind, key, required=False) is None:
            _establish_generation(kind, key)
        else:
            established.append((kind, key))
    _advance_generations(established)
