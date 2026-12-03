"""Private, durable exclusion of managed IMAP folders from native polling."""

from hashlib import sha256

import frappe

from telephony.managed_imap_capture import ManagedIMAPError, valid_scope

TABLE = "telectro_managed_folder_reservation"


class ManagedFolderConfigurationError(ManagedIMAPError):
    """Receiving cannot safely use the configured folder scope."""


def _installed():
    return TABLE in frappe.db.get_tables() or TABLE in frappe.db.get_tables(cached=False)


def install_folder_reservation_table():
    if not _installed():
        frappe.db.sql_ddl("""
            CREATE TABLE IF NOT EXISTS telectro_managed_folder_reservation (
                account_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
                mailbox_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
                address_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
                folder VARBINARY(140) NOT NULL,
                PRIMARY KEY (account_key, mailbox_key, address_key, folder),
                KEY by_mailbox (mailbox_key),
                KEY by_address (address_key)
            ) ENGINE=InnoDB
        """)


def require_legacy_folder_reservations():
    """Keep an upgrade held when managed evidence has no verified reservation."""
    scopes = frappe.db.sql("""
        SELECT account, folder FROM telectro_inbound_mime_capture
        UNION
        SELECT account, folder FROM telectro_imap_fetch_exception
    """)
    if not scopes:
        return
    reservations = set(frappe.db.sql("""
        SELECT account_key, folder FROM telectro_managed_folder_reservation
    """))
    if any(
        not valid_scope(account, folder) or not folder.isascii()
        or (_digest(account.casefold()), folder_key(folder).encode("ascii")) not in reservations
        for account, folder in scopes
    ):
        raise ManagedFolderConfigurationError(
            "Historical managed mailbox evidence requires a verified folder reservation before migration can complete."
        )


def _digest(value):
    return sha256(value.encode("utf-8")).hexdigest() if value else None


def _keys(account):
    name = (account.name or "").casefold()
    address = (account.email_id or "").strip().casefold()
    host = (account.email_server or "").strip().rstrip(".").casefold()
    login = (account.login_id or account.email_id or "").strip().casefold()
    # Same login on the same host can be reachable over different protocols or ports.
    mailbox = f"{host}\x00{login}" if host and login else ""
    return _digest(name), _digest(mailbox), _digest(address)


def folder_key(folder):
    # IMAP defines INBOX as case-insensitive. Other names are exact wire names.
    return "INBOX" if folder and folder.upper() == "INBOX" else folder


def reserve_folder(account, folder):
    """Record a reservation in the caller's transaction before authorizing receive."""
    from telephony.email01_validation import MailboxEnrollment
    from telephony.managed_imap_intake import selected_folder

    if frappe.session.user != "Administrator":
        raise frappe.PermissionError("Managed folder reservation requires the privileged processing user.")
    selected_folder(account, (account.name, folder), MailboxEnrollment(account.name, folder, ()))
    if not folder.isascii():
        raise ManagedFolderConfigurationError("Managed reservation requires an ASCII wire folder name.")
    keys = _keys(account)
    stored = frappe.get_doc("Email Account", account.name)
    if not all(keys) or keys != _keys(stored):
        raise ManagedFolderConfigurationError("Managed reservation requires a persisted receiving mailbox identity.")
    if not _installed():
        raise ManagedFolderConfigurationError("Managed folder reservation storage is unavailable.")
    frappe.db.sql("""
        INSERT INTO telectro_managed_folder_reservation (account_key, mailbox_key, address_key, folder)
        VALUES (%s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE folder = VALUES(folder)
    """, (*keys, folder_key(folder).encode("ascii")))


def reserved_folders(account):
    """Find reservations even when an Email Account row is renamed or recreated."""
    if not _installed():
        return set()
    # Read current committed reservations even if this worker has an older
    # read snapshot from loading the account. Keep the read locks across the
    # native fetch so a concurrent reservation cannot overtake it.
    rows = frappe.db.sql("""
        SELECT folder FROM telectro_managed_folder_reservation
        WHERE account_key = %s OR mailbox_key = %s OR address_key = %s
        LOCK IN SHARE MODE
    """, _keys(account))
    return {folder.decode("ascii") for (folder,) in rows}


def is_reserved(account, folder):
    if not _installed():
        return False
    return bool(frappe.db.sql("""
        SELECT 1 FROM telectro_managed_folder_reservation
        WHERE account_key = %s AND mailbox_key = %s AND address_key = %s AND folder = %s
        LOCK IN SHARE MODE
    """, (*_keys(account), folder_key(folder).encode("ascii"))))


def native_folders(account, excluded):
    if not account.use_imap or account.service == "Frappe Mail":
        raise ManagedFolderConfigurationError("Native retrieval cannot isolate a reserved IMAP folder.")
    remaining = [row for row in account.imap_folder if folder_key(row.folder_name) not in excluded]
    if any(
        not valid_scope(account.name, row.folder_name)
        or not row.folder_name.isascii() or '"' in row.folder_name or "\\" in row.folder_name
        for row in remaining
    ):
        raise ManagedFolderConfigurationError("Native IMAP folder configuration cannot safely exclude a reserved folder.")
    return remaining
