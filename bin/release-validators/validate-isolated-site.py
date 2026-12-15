"""Observe disposable Docker infrastructure and run a release validator on it."""

import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
from urllib.parse import urlsplit


MOUNT = "/qualification/release-validators"
BENCH = "/home/frappe/frappe-bench"
EVIDENCE = "TELECTRO_RELEASE_ISOLATION"
SERVICES = ("bench", "db", "redis-cache", "redis-queue")
DATA_VOLUMES = {
    "bench": {f"{BENCH}/sites", f"{BENCH}/sites/assets"},
    "db": {"/var/lib/mysql"},
    "redis-cache": {"/data"},
    "redis-queue": {"/data"},
}
VALIDATORS = {
    "ucc": "validate-ucc-correspondence.sh",
    "intake": "validate-structured-email-intake.sh",
    "reporting": "validate-phase2-reporting-containment.sh",
}


def require(condition, message):
    if not condition:
        raise SystemExit(f"RELEASE_ISOLATION_ERROR: {message}")


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True)


def inspect_resources(args):
    project = args.project
    require(re.fullmatch(r"ucc-qual-[a-z0-9][a-z0-9-]+", project), "Use a unique ucc-qual-* project")
    pins = dict(zip(SERVICES, (args.runtime_id, args.db_id, args.redis_id, args.redis_id)))
    require(all(re.fullmatch(r"sha256:[0-9a-f]{64}", pin) for pin in pins.values()),
            "Supply reviewed full local image IDs")
    ids = docker("ps", "-aq", "--filter", f"label=com.docker.compose.project={project}").split()
    require(len(ids) == len(SERVICES), "Project must have only bench, db, redis-cache and redis-queue")
    containers = json.loads(docker("inspect", *ids))
    by_service = {c["Config"]["Labels"]["com.docker.compose.service"]: c for c in containers}
    require(set(by_service) == set(SERVICES), "Unexpected or repeated Compose services")
    images = {item["Id"]: item for item in json.loads(docker("image", "inspect", *sorted(set(pins.values()))))}
    require(set(images) == set(pins.values()) and all(image["Os"] == "linux" for image in images.values())
            and images[args.runtime_id]["Architecture"] == "amd64",
            "Expected a Linux amd64 Bench and pinned Linux infrastructure images")
    network, = json.loads(docker("network", "inspect", f"{project}_isolated"))
    require(network["Internal"] and network["Driver"] == "bridge" and not network["EnableIPv6"]
            and network["Options"].get("com.docker.network.bridge.gateway_mode_ipv4") == "isolated"
            and network["Labels"].get("com.docker.compose.project") == project,
            "Expected a project-owned internal isolated IPv4 bridge")
    require(set(network["Containers"]) == {c["Id"] for c in containers},
            "Unexpected network members")
    endpoints = {}
    inventory = {}
    for service, container in by_service.items():
        host = container["HostConfig"]
        config = container["Config"]
        net = container["NetworkSettings"]
        require(container["Image"] == pins[service] and container["State"]["Running"],
                f"{service}: image or running state changed")
        require(set(net["Networks"]) == {network["Name"]} and not host["PublishAllPorts"]
                and not host["PortBindings"] and not any((net.get("Ports") or {}).values())
                and not host.get("ExtraHosts") and not host.get("Dns")
                and not host.get("Links") and not host.get("VolumesFrom")
                and not host["Privileged"] and not host.get("CapAdd")
                and host["PidMode"] in ("", "private") and host["IpcMode"] in ("", "private"),
                f"{service}: isolation settings changed")
        if service == "bench":
            require(config["Entrypoint"] == ["/bin/sleep", "infinity"] and not config["Cmd"]
                    and config["User"] == "frappe" and config["WorkingDir"] == BENCH,
                    "Bench must run only sleep as frappe")
            process_lines = docker("top", container["Id"], "-eo", "pid,args").splitlines()
            processes = [line.split(maxsplit=1) for line in process_lines[1:]]
            idle_command = "/bin/sleep infinity"
            allowed = {idle_command}
            if images[container["Image"]]["Architecture"] == "amd64":
                allowed.add("/run/rosetta/rosetta /bin/sleep " + idle_command)
            require(len(processes) == 1 and len(processes[0]) == 2
                    and processes[0][0] == str(container["State"]["Pid"])
                    and processes[0][1] in allowed, "Bench has unexpected processes")
        ip = net["Networks"][network["Name"]]["IPAddress"]
        require(ipaddress.ip_address(ip).version == 4, f"{service}: missing IPv4 endpoint")
        if service != "bench":
            endpoints[service] = ip
        mounts = []
        for mount in container["Mounts"]:
            dest = mount["Destination"]
            if mount["Type"] == "volume":
                name = mount["Name"]
                users = docker("ps", "-aq", "--no-trunc", "--filter", f"volume={name}").split()
                volume, = json.loads(docker("volume", "inspect", name))
                labels = volume.get("Labels") or {}
                owned_named = (name.startswith(project + "_")
                               and labels.get("com.docker.compose.project") == project)
                declared = dest in (images[container["Image"]]["Config"].get("Volumes") or {})
                owned_anonymous = re.fullmatch(r"[0-9a-f]{64}", name) and declared
                require((dest in DATA_VOLUMES[service] or declared)
                        and users == [container["Id"]] and volume["Driver"] == "local"
                        and not volume.get("Options") and (owned_named or owned_anonymous),
                        f"{service}: volume ownership or backing storage is unproven: {name}")
                mounts.append({"volume": name, "destination": dest, "rw": mount["RW"]})
                continue
            require(mount["Type"] == "bind" and not mount["RW"], f"{service}: unexpected writable mount")
            source = Path(mount["Source"])
            # Docker Desktop exposes some macOS binds using its VM's host-mount prefix.
            if sys.platform == "darwin" and source.is_relative_to("/host_mnt"):
                source = Path("/") / source.relative_to("/host_mnt")
            source = source.resolve(strict=True)
            if service == "bench" and dest == MOUNT:
                expected = Path(__file__).resolve().parent
                require(source == expected, "Mount the reviewed validator directory")
            else:
                require((service == "db" and dest == "/run/secrets/mariadb_root_password"
                         or service == "bench" and args.source_overlay and dest.startswith(BENCH + "/apps/"))
                        and source.is_relative_to(args.staging),
                        f"{service}: unapproved bind mount destination or source: {dest}")
            mounts.append({"bind": str(source), "reported_bind": mount["Source"], "destination": dest, "rw": False})
        require(DATA_VOLUMES[service] <= {m["destination"] for m in mounts if "volume" in m and m["rw"]},
                f"{service}: missing disposable data volume")
        if service == "bench":
            require(any(m["destination"] == MOUNT and "bind" in m for m in mounts),
                    "Missing read-only validator mount")
        image = images[container["Image"]]
        inventory[service] = {"id": container["Id"], "image": container["Image"], "mounts": mounts,
                              "platform": f"{image['Os']}/{image['Architecture']}"}
    bench = by_service["bench"]
    return {
        "project": project,
        "site": args.site,
        "validator": args.validator,
        "hostname": bench["Config"]["Hostname"],
        "site_host": f"{project}.invalid",
        "network": network["Id"],
        "endpoints": endpoints,
        "containers": inventory,
        "source_overlay": args.source_overlay,
    }


def check_site_configuration(frappe, site, *, validator=None):
    """Reconcile Docker observations with the site before connecting to MariaDB."""
    evidence = json.loads(os.environ.get(EVIDENCE, "{}"))
    require(evidence.get("hostname") == socket.gethostname() and evidence.get("site") == site,
            "Run through the host Docker inspection helper for this container and site")
    if validator is not None:
        require(evidence.get("validator") == validator, f"Expected isolated {validator} launcher evidence")
    require(site == "frontend" or re.fullmatch(r"[a-z0-9][a-z0-9-]*\.invalid", site),
            "Expected frontend or a synthetic .invalid site")
    site_dirs = sorted(path.parent.name for path in Path(".").glob("*/site_config.json")
                       if path.is_file())
    require(site_dirs == [site] and not Path(site).is_symlink(), "Bench must contain one disposable site")
    with Path("/proc/net/route").open() as rules:
        require(not any(fields[1] == "00000000" for line in list(rules)[1:]
                        if (fields := line.split())), "Bench has an IPv4 default route")
    with Path("/proc/net/ipv6_route").open() as rules:
        require(not any(fields[0] == "0" * 32 and fields[1] == "00"
                        and int(fields[8], 16) & 1 and not int(fields[8], 16) & 0x200
                        for line in rules if (fields := line.split())), "Bench has an IPv6 default route")
    for config_path in (Path("common_site_config.json"), Path(site) / "site_config.json"):
        require(not config_path.is_symlink(), "Unexpected symlink to a site config")
        if config_path.is_file():
            require(not json.loads(config_path.read_text()).get("extra_config"),
                    "Dynamic site config hooks are forbidden in qualification")
    conf = frappe.get_site_config(sites_path=".", site_path=site)
    host = urlsplit(conf.get("host_name") or "")
    require(host.scheme in {"http", "https"} and host.hostname == evidence["site_host"]
            and not host.username and not host.password and not host.port
            and host.path in ("", "/") and not host.query and not host.fragment,
            "Site URL must use the project-specific .invalid hostname")
    require(conf.get("allow_tests") in (1, "1") and conf.get("mute_emails") in (1, "1"),
            "Allow tests and mute email in the disposable site configuration")
    require(any(conf.get(k) in (1, "1") for k in ("pause_scheduler", "disable_scheduler")),
            "Scheduler protection is missing")
    dedicated = conf.get("task_notification_email")
    require(dedicated is None or isinstance(dedicated, dict) and dedicated.get("enabled") in (None, False),
            "Dedicated transport must stay disabled")
    require(conf.get("db_type") == "mariadb" and not conf.get("server_script_enabled")
            and not conf.get("db_socket") and conf.get("db_name") and conf.get("db_password"),
            "Unsafe or incomplete MariaDB site configuration")
    endpoints = evidence["endpoints"]

    def require_endpoint(hostname, expected, port):
        require(hostname and {r[4][0] for r in socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)}
                == {expected}, "Site service resolves outside the inspected qualification network")

    require(int(conf.get("db_port") or 3306) == 3306, "Unexpected MariaDB port")
    require_endpoint(conf.get("db_host"), endpoints["db"], 3306)
    for key, service in (("redis_queue", "redis-queue"), ("redis_cache", "redis-cache"),
                         ("redis_socketio", "redis-queue")):
        if key == "redis_socketio" and not conf.get(key):
            continue
        target = urlsplit(conf.get(key) or "")
        require(target.scheme == "redis" and target.port == 6379 and not target.username
                and not target.password and target.path in ("", "/0") and not target.query
                and not target.fragment, f"Unexpected disposable Redis URL: {key}")
        require_endpoint(target.hostname, endpoints[service], 6379)
    print("RELEASE_ISOLATED_INFRASTRUCTURE=PASS", flush=True)


def check_site_database(frappe):
    from cryptography.fernet import Fernet
    from frappe.utils.background_jobs import get_redis_conn
    from frappe.utils.scheduler import is_scheduler_inactive
    from rq import Worker

    key = frappe.conf.get("encryption_key")
    require(isinstance(key, str) and bool(key), "A disposable site encryption key is required")
    Fernet(key.encode())
    require(is_scheduler_inactive(verbose=False), "The effective site scheduler is active")
    require(not Worker.all(connection=get_redis_conn()), "Queue workers are registered")
    require(frappe.get_installed_apps() == ["frappe", "erpnext", "helpdesk", "telephony"],
            "Installed application order changed")
    require(frappe.db.sql("SELECT @@tx_isolation")[0][0] == "REPEATABLE-READ",
            "Site regressions require MariaDB REPEATABLE-READ")
    require(not frappe.db.sql("SELECT 1 FROM `__Auth` WHERE encrypted=1 LIMIT 1"),
            "Fresh synthetic site contains stored encrypted credentials")
    require(not frappe.db.exists("Email Account", {"enable_incoming": 1})
            and not frappe.db.exists("Email Account", {"enable_outgoing": 1}),
            "All baseline Email Accounts must be disabled")
    print(f"RELEASE_ISOLATED_MARIADB={frappe.db.sql('SELECT VERSION()')[0][0]}", flush=True)
    print("RELEASE_ISOLATED_SITE_PREFLIGHT=PASS", flush=True)


def check_install_fixture_baseline(frappe):
    """Allow the pinned Helpdesk installation sample and native empty folders."""
    from frappe.utils import strip_html
    from helpdesk.setup import welcome_ticket

    require(welcome_ticket.AUTHOR_NAME == "John Doe" and welcome_ticket.AUTHOR_EMAIl == "john@example.com",
            "Helpdesk's native sample identity changed")
    tickets = frappe.db.sql("""
        SELECT name, subject, description, raised_by, contact, customer, owner, via_customer_portal
        FROM `tabHD Ticket`
    """, as_dict=True)
    contacts = frappe.db.sql("SELECT name, first_name, email_id, user FROM `tabContact`", as_dict=True)
    require(len(tickets) <= 1 and len(contacts) == len(tickets), "Unexpected baseline Ticket or Contact inventory")
    welcome = str(tickets[0].name) if tickets else None
    if tickets:
        ticket, = tickets
        contact, = contacts
        description = strip_html(ticket.description or "").split()
        sample = strip_html(welcome_ticket.CONTENT).split()
        require(ticket.subject == "Welcome to Helpdesk" and ticket.owner == "Administrator"
                and ticket.raised_by == contact.email_id == "john@example.com"
                and ticket.contact == contact.name and contact.first_name == "John Doe" and not contact.user
                and not ticket.customer and ticket.via_customer_portal == 1
                and description == sample,
                "Unexpected Helpdesk welcome Ticket or Contact state")
    communications = frappe.db.sql("""
        SELECT reference_doctype, reference_name, subject, content, sender, recipients, cc, bcc,
               communication_type, communication_medium, sent_or_received, owner, email_account,
               custom_telectro_audience
        FROM tabCommunication
    """, as_dict=True)
    require(len(communications) <= bool(welcome), "Unexpected baseline Communication inventory")
    for row in communications:
        require(row.reference_doctype == "HD Ticket" and str(row.reference_name) == welcome
                and row.subject == "Re: Welcome to Helpdesk" and row.sender == "admin@example.com"
                and row.communication_type == "Communication" and row.communication_medium == "Email"
                and row.sent_or_received == "Received" and row.owner == "Administrator"
                and not any((row.recipients, row.cc, row.bcc, row.email_account, row.custom_telectro_audience))
                and strip_html(row.content or "").split() == strip_html(welcome_ticket.CONTENT).split(),
                "Unexpected Helpdesk welcome Communication")
    for row in frappe.db.sql("SELECT parent, parenttype, email_id FROM `tabContact Email`", as_dict=True):
        require(welcome and row.parent == contacts[0].name and row.parenttype == "Contact"
                and row.email_id == "john@example.com", "Unexpected baseline Contact Email")
    for row in frappe.db.sql("""
        SELECT file_name, folder, is_folder, file_url, attached_to_doctype, attached_to_name FROM `tabFile`
    """, as_dict=True):
        require(row.file_name in {"Home", "Attachments", "Helpdesk"}
                and row.folder in (None, "", "Home") and row.is_folder
                and not row.file_url and not row.attached_to_doctype and not row.attached_to_name,
                "Unexpected baseline File")
    for doctype, link, kind, actor in (
        ("ToDo", "reference_name", "reference_type", "allocated_to"),
        ("DocShare", "share_name", "share_doctype", "user"),
        ("HD Ticket Activity", "ticket", None, None),
        ("Notification Log", "document_name", "document_type", "for_user"),
        ("HD Notification", "reference_ticket", None, None),
        ("Comment", "reference_name", "reference_doctype", None),
    ):
        fields = [key for key in (link, kind, actor) if key]
        for row in frappe.get_all(doctype, fields=fields):
            require(welcome and str(row.get(link)) == welcome and (not kind or row.get(kind) == "HD Ticket")
                    and (not actor or row.get(actor) == "Administrator"),
                    f"Unexpected baseline {doctype}")


def prepare_fixtures(frappe, *, reporting=False):
    """Seed synthetic fixture identities once, after preflight, on a fresh site."""
    from frappe.model.base_document import BaseDocument
    from frappe.utils.nestedset import rebuild_tree
    from helpdesk.utils import get_customer

    def identities(doctype):
        return set(frappe.db.get_values(doctype, {}, "name", pluck=True, order_by=None))

    require(identities("User") == {"Administrator", "Guest"}, "Expected only native built-in users")
    check_install_fixture_baseline(frappe)
    for doctype in ("HD Customer", "Customer", "Company", "TELECTRO Partner",
                    "TELECTRO Task Notification Intent", "TELECTRO Data Request Notification Intent",
                    "Email Queue", "Email Queue Recipient", "Email Account", "HD Team Member", "HD Agent"):
        require(not identities(doctype), f"Expected a fresh fixture baseline: {doctype}")
    require(identities("Location") <= {"Pilot Sites"}, "Baseline contains pre-existing Locations")

    seeded = []

    def insert(doctype, name, **fields):
        BaseDocument.db_insert(frappe.get_doc({"doctype": doctype, "name": name, **fields}))
        seeded.append((doctype, name, fields))

    def seed_or_verify(doctype, name, **fields):
        if frappe.db.exists(doctype, name):
            existing = frappe.db.get_value(doctype, name, list(fields), as_dict=True)
            require(existing and all(existing[key] == val for key, val in fields.items()),
                    f"Migration-provisioned fixture has unexpected state: {doctype} {name}")
        else:
            insert(doctype, name, **fields)

    def user(email, label, kind, *roles):
        insert("User", email, email=email, first_name=label, user_type=kind, enabled=1, language="en")
        for role in roles:
            require(frappe.db.exists("Role", role), f"Missing installed fixture role: {role}")
            insert("Has Role", f"{email}/{role}", parent=email, parenttype="User",
                   parentfield="roles", role=role)

    def commit_and_verify():
        frappe.db.commit()
        for doctype, name, fields in seeded:
            record = frappe.db.get_value(doctype, name, list(fields), as_dict=True)
            require(record and all(record[key] == val for key, val in fields.items()),
                    f"Synthetic fixture failed its committed readback: {doctype} {name}")
        frappe.db.rollback()
        seeded.clear()

    seed_or_verify("Location", "Pilot Sites", location_name="Pilot Sites", is_group=1)
    seed_or_verify("HD Team", "CCTV", team_name="CCTV")
    if not frappe.db.exists("Gender", {}):
        insert("Gender", "Synthetic", gender="Synthetic")
    insert("Company", "UCC Synthetic Company", company_name="UCC Synthetic Company", abbr="UCCS")
    for mailbox in ("Helpdesk", "Routing", "PABX"):
        insert("Email Account", mailbox, email_account_name=mailbox, email_id=f"{mailbox.lower()}@example.invalid",
               email_server="mail.example.invalid", enable_incoming=0, enable_outgoing=0, append_to="HD Ticket")
    for label in ("A", "B"):
        org = f"UCC Synthetic Customer {label}"
        email = f"ucc-customer-{label.lower()}@example.invalid"
        campus = f"UCC Synthetic Campus {label}"
        insert("Customer", org, customer_name=org, customer_type="Company")
        insert("Location", campus, location_name=campus, is_group=1, parent_location="Pilot Sites",
               custom_customer=org, custom_customer_visibility="Customer-safe", custom_ticket_selectability="Selectable")
        insert("HD Customer", org, customer_name=org, custom_erp_customer=org)
        user(email, org, "Website User", "Customer")
        insert("Contact", email, first_name=org, email_id=email, user=email)
        insert("Dynamic Link", f"ucc-customer-{label}", parent=email, parenttype="Contact", parentfield="links",
               link_doctype="HD Customer", link_name=org)
        require(get_customer(email) == [org], f"Synthetic Customer link is incomplete: {label}")

    user("ucc-manager@example.invalid", "UCC Synthetic Manager", "System User", "System Manager")
    user("ucc-partner-reader@example.invalid", "UCC Synthetic Partner Reader", "System User",
         "TELECTRO-POC Role - Partner")
    tech = "ucc-technician@example.invalid"
    user(tech, "UCC Synthetic Technician", "System User", "Agent", "TELECTRO-POC Role - Tech")
    partner = "UCC Synthetic Partner"
    creator = "ucc-partner@example.invalid"
    user(creator, partner, "System User", "TELECTRO-POC Role - Partner Creator")
    insert("TELECTRO Partner", partner, partner_name=partner, enabled=1, default_dispatch_user=creator)
    insert("TELECTRO Partner Member", "ucc-synthetic-member", parent=partner, parenttype="TELECTRO Partner",
           parentfield="members", user=creator, enabled=1)
    rebuild_tree("Location", "parent_location")
    commit_and_verify()
    print("RELEASE_ISOLATED_SYNTHETIC_FIXTURES=PASS", flush=True)

    if reporting:
        from telephony import supervisor_reporting_grant as grants

        supervisor = "ucc-reporting-supervisor@example.invalid"
        employee = "UCC Reporting Technician"
        company = "UCC Synthetic Company"
        customer = "Boschendal"
        user(supervisor, "Synthetic Reporting Supervisor", "System User",
             "Agent", "Support Team", grants.SUPERVISOR_ROLE)
        insert("Employee", employee, employee_name="Synthetic Reporting Technician",
               status="Active", user_id=tech, company=company)
        insert("HD Customer", customer, customer_name=customer)
        frappe.clear_cache(user=supervisor)
        grants._require_supervisor(supervisor)
        identity = grants._resolve_technician_identity(tech)
        require((identity.user, identity.employee, identity.company) == (tech, employee, company),
                "Synthetic Reporting Technician identity did not resolve")
        require(not frappe.db.exists(grants.DOCTYPE, {
            "supervisor_user": supervisor, "employee": employee, "company": company,
        }), "Synthetic Reporting grant scope must be unused")
        require(frappe.has_permission("HD Customer", "read", doc=customer, user=supervisor),
                "Synthetic Reporting Supervisor must be able to read the HD Customer")
        require(not frappe.has_permission("Timesheet", "read", user=supervisor),
                "Synthetic Reporting Supervisor must not have Timesheet read access")
        commit_and_verify()
        print("REPORTING_SYNTHETIC_READER_WITHOUT_TIMESHEET_ACCESS=PASS", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("validator", choices=VALIDATORS)
    parser.add_argument("--project", required=True)
    parser.add_argument("--site", default="frontend")
    parser.add_argument("--runtime-id", required=True)
    parser.add_argument("--db-id", required=True)
    parser.add_argument("--redis-id", required=True)
    parser.add_argument("--staging", required=True, type=lambda p: Path(p).resolve(strict=True))
    parser.add_argument("--source-overlay", action="store_true")
    parser.add_argument("--inspect-only", action="store_true")
    args = parser.parse_args()
    require(args.site == "frontend" or (args.validator == "ucc"
            and re.fullmatch(r"[a-z0-9][a-z0-9-]*\.invalid", args.site)), "Unexpected site")
    try:
        evidence = inspect_resources(args)
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"RELEASE_ISOLATION_ERROR: Docker inspection failed (status {exc.returncode})") from None
    print(json.dumps(evidence, sort_keys=True), flush=True)
    if args.inspect_only:
        return
    result = subprocess.run([
        "docker", "exec", "-e", f"{EVIDENCE}={json.dumps(evidence, separators=(',', ':'))}",
        "-e", f"UCC_VALIDATION_SITE={args.site}", evidence["containers"]["bench"]["id"],
        "bash", f"{MOUNT}/{VALIDATORS[args.validator]}", "--isolated-site",
    ], check=False)
    raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
