"""Private MariaDB storage for exact IMAP evidence. No DocType or public API."""

import json
from base64 import b64encode
from dataclasses import dataclass, field
from hashlib import sha256

import frappe

from telephony.email_intake_receipts import _positive_imap

TABLE = "telectro_inbound_mime_capture"
EXCEPTION_TABLE = "telectro_imap_fetch_exception"
EXCEPTION_CODES = frozenset({"oversized_mime", "incomplete_mime"})
MAX_MIME_BYTES = 4 * 1024 * 1024


class ManagedIMAPError(RuntimeError):
    """A sanitized transport or capture failure."""


def install_capture_table():
    tables = set(frappe.db.get_tables())
    if TABLE not in tables:
        frappe.db.sql_ddl("""
            CREATE TABLE IF NOT EXISTS telectro_inbound_mime_capture (
                capture_no BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                transport_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
                scope_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
                account VARCHAR(140) NOT NULL,
                folder VARCHAR(140) NOT NULL,
                uidvalidity INT UNSIGNED NOT NULL,
                uid INT UNSIGNED NOT NULL,
                mime MEDIUMBLOB NOT NULL,
                byte_length INT UNSIGNED NOT NULL,
                fingerprint CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
                captured_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
                receipt VARCHAR(140) DEFAULT NULL,
                processed_at DATETIME(6) DEFAULT NULL,
                UNIQUE KEY transport_identity (transport_key),
                KEY outstanding (scope_key, processed_at, capture_no),
                KEY mailbox_epoch (scope_key, uidvalidity, uid)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin
        """)
    if EXCEPTION_TABLE not in tables:
        frappe.db.sql_ddl("""
            CREATE TABLE IF NOT EXISTS telectro_imap_fetch_exception (
                transport_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL PRIMARY KEY,
                scope_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
                account VARCHAR(140) NOT NULL,
                folder VARCHAR(140) NOT NULL,
                uidvalidity INT UNSIGNED NOT NULL,
                uid INT UNSIGNED NOT NULL,
                failure_code VARCHAR(32) NOT NULL,
                attempts BIGINT UNSIGNED NOT NULL DEFAULT 1,
                first_failed_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
                last_failed_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
                resolved_at DATETIME(6) DEFAULT NULL,
                KEY mailbox_epoch (scope_key, uidvalidity, uid),
                KEY outstanding (scope_key, resolved_at, first_failed_at, transport_key)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin
        """)


def _identity_hash(*parts):
    return sha256(json.dumps(parts, separators=(",", ":")).encode("ascii")).hexdigest()


def valid_scope(account, folder):
    return all(
        isinstance(value, str) and 0 < len(value) <= 140 and "\x00" not in value
        and "\r" not in value and "\n" not in value
        for value in (account, folder)
    )


@dataclass(frozen=True)
class TransportIdentity:
    account: str
    folder: str
    uidvalidity: int
    uid: int

    def __post_init__(self):
        if not valid_scope(self.account, self.folder) or not all(
            type(value) is int and _positive_imap(value) for value in (self.uidvalidity, self.uid)
        ):
            raise ManagedIMAPError("Managed IMAP transport identity is invalid.")

    @property
    def key(self):
        return _identity_hash(self.account, self.folder, self.uidvalidity, self.uid)


@dataclass(frozen=True)
class CapturedMail:
    identity: TransportIdentity
    mime: bytes = field(repr=False)
    receipt: str | None


def capture(identity, mime):
    """Insert in the caller's capture transaction and verify the winner under lock."""
    if type(mime) is not bytes or not 0 < len(mime) <= MAX_MIME_BYTES:
        raise ManagedIMAPError("Managed IMAP message exceeds capture limits or has no MIME bytes.")
    values = (
        identity.key, _identity_hash(identity.account, identity.folder), identity.account,
        identity.folder, identity.uidvalidity, identity.uid, b64encode(mime).decode("ascii"),
        len(mime), sha256(mime).hexdigest(),
    )
    # Use the current MariaDB connection without Frappe SQL debug logging
    # of parameters. Base64 is ASCII on the wire and decoded into a BLOB.
    try:
        db = frappe.db
        if not db._conn:
            db.connect()
        with db._conn.cursor() as cursor:
            cursor.execute("""
                INSERT INTO telectro_inbound_mime_capture
                    (transport_key, scope_key, account, folder, uidvalidity, uid, mime, byte_length, fingerprint)
                VALUES (%s, %s, %s, %s, %s, %s, FROM_BASE64(%s), %s, %s)
                ON DUPLICATE KEY UPDATE transport_key = transport_key
            """, values)
    except Exception:
        raise ManagedIMAPError("Managed IMAP capture could not be persisted.") from None
    row = load(identity.key, for_update=True)
    if row.identity != identity or row.mime != mime:
        raise ManagedIMAPError("Managed IMAP transport identity conflicts with captured evidence.")
    frappe.db.sql("""
        UPDATE telectro_imap_fetch_exception SET resolved_at = CURRENT_TIMESTAMP(6)
        WHERE transport_key = %s AND resolved_at IS NULL
    """, identity.key)
    return row


def load(key, *, for_update=False):
    lock = " FOR UPDATE" if for_update else ""
    rows = frappe.db.sql(f"""
        SELECT account, folder, uidvalidity, uid, mime, byte_length, fingerprint, receipt
        FROM telectro_inbound_mime_capture WHERE transport_key = %s{lock}
    """, key, as_dict=True)
    if not rows:
        raise ManagedIMAPError("Managed IMAP capture is missing.")
    row = rows[0]
    identity = TransportIdentity(row.account, row.folder, row.uidvalidity, row.uid)
    if (
        identity.key != key or type(row.mime) is not bytes or len(row.mime) != row.byte_length
        or sha256(row.mime).hexdigest() != row.fingerprint
    ):
        raise ManagedIMAPError("Managed IMAP capture failed integrity verification.")
    return CapturedMail(identity, row.mime, row.receipt)


def outstanding(account, folder, limit):
    return frappe.db.sql("""
        SELECT transport_key FROM telectro_inbound_mime_capture
        WHERE scope_key = %s AND processed_at IS NULL ORDER BY capture_no LIMIT %s
    """, (_identity_hash(account, folder), limit), pluck=True)


def known_uids(account, folder, epoch, uids):
    """Exclude captured and durably recorded exceptions from the fresh fetch lane."""
    values = (_identity_hash(account, folder), epoch, tuple(uids))
    return set(frappe.db.sql("""
        SELECT uid FROM telectro_inbound_mime_capture
        WHERE scope_key = %s AND uidvalidity = %s AND uid IN %s
        UNION
        SELECT uid FROM telectro_imap_fetch_exception
        WHERE scope_key = %s AND uidvalidity = %s AND uid IN %s
    """, (*values, *values), pluck=True))


def record_fetch_exception(identity, code):
    if code not in EXCEPTION_CODES:
        raise ManagedIMAPError("Managed IMAP exception code is invalid.")
    # Same lock order as successful capture. A concurrent winner's
    # already captured MIME cannot be reopened by a failed fetch.
    captured = frappe.db.sql("""
        SELECT transport_key FROM telectro_inbound_mime_capture
        WHERE transport_key = %s FOR UPDATE
    """, identity.key)
    frappe.db.sql("""
        INSERT INTO telectro_imap_fetch_exception
            (transport_key, scope_key, account, folder, uidvalidity, uid, failure_code, resolved_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, CASE WHEN %s THEN CURRENT_TIMESTAMP(6) ELSE NULL END)
        ON DUPLICATE KEY UPDATE
            attempts = attempts + 1, failure_code = VALUES(failure_code),
            last_failed_at = CURRENT_TIMESTAMP(6),
            resolved_at = COALESCE(resolved_at, VALUES(resolved_at))
    """, (
        identity.key, _identity_hash(identity.account, identity.folder), identity.account,
        identity.folder, identity.uidvalidity, identity.uid, code, bool(captured),
    ))


def can_retry_fetch(identity):
    return bool(frappe.db.sql("""
        SELECT 1 FROM telectro_imap_fetch_exception
        WHERE transport_key = %s AND resolved_at IS NULL
    """, identity.key))


def fetch_exceptions(account, folder, *, limit=25):
    """Private operational view, including the capture and business completion states."""
    if frappe.session.user != "Administrator":
        raise frappe.PermissionError("Managed IMAP exceptions require privileged access.")
    if type(limit) is not int or not 0 < limit <= 25:
        raise ManagedIMAPError("Managed IMAP exception view limit is invalid.")
    return frappe.db.sql("""
        SELECT e.account, e.folder, e.uidvalidity, e.uid, e.failure_code, e.attempts,
               e.first_failed_at, e.last_failed_at, e.resolved_at,
               c.transport_key IS NOT NULL AS mime_captured, c.receipt IS NOT NULL AS processed
        FROM telectro_imap_fetch_exception e
        LEFT JOIN telectro_inbound_mime_capture c ON c.transport_key = e.transport_key
        WHERE e.scope_key = %s
        ORDER BY e.resolved_at IS NOT NULL, e.first_failed_at, e.transport_key LIMIT %s
    """, (_identity_hash(account, folder), limit), as_dict=True)


def mark_processed(identity, receipt):
    if not receipt:
        raise ManagedIMAPError("Managed IMAP processing did not establish an inbound receipt.")
    # Receipt and completion are committed by the owner of the receive transaction.
    frappe.db.sql("""
        UPDATE telectro_inbound_mime_capture
        SET receipt = %s, processed_at = CURRENT_TIMESTAMP(6)
        WHERE transport_key = %s AND processed_at IS NULL
    """, (receipt, identity.key))
    saved = frappe.db.sql("""
        SELECT receipt FROM telectro_inbound_mime_capture WHERE transport_key = %s FOR UPDATE
    """, identity.key, pluck=True)
    if saved != [receipt]:
        raise ManagedIMAPError("Managed IMAP completion conflicts with the inbound receipt.")
