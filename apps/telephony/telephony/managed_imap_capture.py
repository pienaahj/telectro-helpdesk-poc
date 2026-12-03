"""Private MariaDB storage for exact IMAP evidence. No DocType or public API."""

import json
from base64 import b64encode
from dataclasses import dataclass, field
from hashlib import sha256

import frappe

from telephony.email_intake_receipts import _positive_imap

TABLE = "telectro_inbound_mime_capture"
MAX_MIME_BYTES = 4 * 1024 * 1024


class ManagedIMAPError(RuntimeError):
    """A sanitized transport or capture failure."""


def install_capture_table():
    if TABLE in frappe.db.get_tables():
        return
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


def captured_uids(account, folder, epoch, uids):
    return set(frappe.db.sql("""
        SELECT uid FROM telectro_inbound_mime_capture
        WHERE scope_key = %s AND uidvalidity = %s AND uid IN %s
    """, (_identity_hash(account, folder), epoch, tuple(uids)), pluck=True))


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
