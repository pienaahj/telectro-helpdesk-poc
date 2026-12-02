"""Synthetic EMAIL-01 parser and read-only eligibility acceptance."""

from dataclasses import replace
from html import escape
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import frappe

from telephony.email01_parser import (
    LABELS,
    MAX_BODY_LENGTH,
    MAX_BODY_LINES,
    SERVICE_AREA_IDS,
    FindingStatus,
    merge_submission_fields,
    parse_email01,
    select_service_area,
)
from telephony.email01_validation import (
    CustomerRelationship,
    EquipmentFact,
    LocationFact,
    MailboxEnrollment,
    Outcome,
    Requirements,
    ServiceEntitlement,
    VerifiedSender,
    read_verified_sender,
    validate_email01,
)

BEGIN = "--- BEGIN EMAIL-01 ---"
END = "--- END EMAIL-01 ---"
GENERAL = MailboxEnrollment(
    "Synthetic General", "INBOX", frozenset({"PABX", "Internet Connection", "CCTV", "SIM", "Data Request"}),
)
DEDICATED = MailboxEnrollment("Synthetic Cameras", "Requests", GENERAL.service_areas, "CCTV")
CUSTOMER = CustomerRelationship(
    "contact-1", "helpdesk-customer-1", "customer-1", ("Example Distribution",), "Alex Morgan", "+27 11 555 0101",
)
SENDER = VerifiedSender("sender@example.invalid", (CUSTOMER,))
CAMPUS = LocationFact("customer-1", "campus-1", "Riverside Warehouse")
FAULT_POINT = replace(CAMPUS, label="Loading bay two", site="point-1", fault_category="Buildings")
OTHER_LOCATION = LocationFact("customer-2", "campus-2", "Other Customer Campus", site="point-2")


def body(**values):
    fields = {
        "request_type": "Fault Report",
        "service_area": "3 - CCTV",
        "description": "The two loading-bay cameras stopped recording.",
        "business_impact": "Security cannot review loading-bay recordings.",
        **values,
    }
    return "\n".join([
        BEGIN, *(f"{label}: {fields.get(key, '')}" for label, key in LABELS.items()), END,
    ])


def as_html(plain):
    return "<div>" + "<br>\n".join(escape(line) for line in plain.splitlines()) + "</div>"


def finding_codes(result):
    return {finding.code for finding in result.findings}


class TestEmail01Parser(TestCase):
    def test_body_block_is_recognized_without_subject_prefix(self):
        parsed = parse_email01(subject="Our cameras", plain_text=body())
        self.assertTrue(parsed.recognized)
        self.assertEqual(parsed.values["service_area"], "3 - CCTV")
        self.assertEqual(parsed.values["location"], "")
        self.assertFalse(parsed.findings)

    def test_text_and_html_equivalence_with_multiline_description(self):
        plain = body(description="First line.\nSecond line:\nA colon is allowed.")
        converted = as_html(plain).replace("First line.", "<strong>First line.</strong>")
        for parsed in (
            parse_email01(plain_text=plain),
            parse_email01(html=converted),
            parse_email01(plain_text=plain, html=converted),
        ):
            self.assertEqual(parsed.values["description"], "First line.\nSecond line:\nA colon is allowed.")
            self.assertFalse(parsed.findings)

    def test_text_and_html_alternative_can_use_equivalent_selection_spellings(self):
        parsed = parse_email01(
            plain_text=body(service_area="2"),
            html=as_html(body(service_area="2 — Fibre")),
        )
        self.assertFalse(parsed.findings)

    def test_html_preformatted_and_simple_table_lines(self):
        pre = parse_email01(html=f"<pre>{escape(body())}</pre>")
        self.assertFalse(pre.findings)
        table = parse_email01(html=f"""
          <p>{BEGIN}</p>
          <table>
            <tr><td>Request Type:</td><td>Fault Report</td></tr>
            <tr><td>Service Area:</td><td>3</td></tr>
          </table>
          <p>{END}</p>
        """)
        self.assertEqual(table.values, {"request_type": "Fault Report", "service_area": "3"})
        self.assertFalse(table.findings)

    def test_all_six_stable_ids_and_added_areas_without_ids(self):
        expected = {"1": "PABX", "2": "Internet Connection", "3": "CCTV", "4": "SIM",
                    "5": "Data Request", "6": None}
        self.assertEqual(SERVICE_AREA_IDS, expected)
        for code, canonical in expected.items():
            with self.subTest(code=code):
                self.assertEqual(select_service_area(code), (canonical, None))
        self.assertEqual(select_service_area("6 - Not sure"), (None, None))
        self.assertIsNotNone(select_service_area("7")[1])

    def test_canonical_names_guide_labels_and_approved_aliases(self):
        selections = {
            "PABX": ("PABX", "PABX/Telephone Systems", "Telephone", "Telephone Systems"),
            "Internet Connection": ("Internet Connection", "Internet Connection / Connectivity", "Internet", "Fiber", "Fibre"),
            "CCTV": ("CCTV", "CCTV / Security Cameras", "Security Cameras"),
            "SIM": ("SIM", "SIM / Mobile Connectivity", "SIM Card", "Mobile Connectivity"),
            "Data Request": ("Data Request",),
            "Routing": ("Routing",),
            "Faults": ("Faults",),
            "Quotes & Site Surveys": ("Quotes & Site Surveys",),
            "Other": ("Other",),
            None: ("Not sure", "Unresolved / Not sure"),
        }
        for canonical, spellings in selections.items():
            for spelling in spellings:
                with self.subTest(spelling=spelling):
                    self.assertEqual(select_service_area(f"  {spelling.upper()}  "), (canonical, None))
        for spelling in (" 2 — Internet    Connection ", "2–Internet", "2 - Fibre"):
            self.assertEqual(select_service_area(spelling), ("Internet Connection", None))

    def test_invalid_service_areas_and_mismatching_pairs_are_reported_by_parser(self):
        samples = {
            "2 - CCTV": "service_area_selection_conflict",
            "6 - PABX": "service_area_selection_conflict",
            "2, 3": "invalid_service_area_selection",
            "2 - Internet Connection / 3 - CCTV": "invalid_service_area_selection",
            "PABX / Internet Connection / CCTV / SIM / Data Request / Not sure": "invalid_service_area_selection",
            "Network": "invalid_service_area_selection",
            "Data": "invalid_service_area_selection",
            "Fault": "invalid_service_area_selection",
            "Connectivity": "invalid_service_area_selection",
            "99": "invalid_service_area_selection",
        }
        for value, code in samples.items():
            with self.subTest(value=value):
                parsed = parse_email01(plain_text=body(service_area=value))
                finding, = parsed.findings
                self.assertEqual((finding.field, finding.code), ("service_area", code))

    def test_duplicate_service_area_is_conflicting_even_if_equal(self):
        parsed = parse_email01(plain_text=body().replace(END, f"Service Area: 3\n{END}"))
        self.assertNotIn("service_area", parsed.values)
        finding, = parsed.findings
        self.assertEqual((finding.field, finding.status), ("service_area", FindingStatus.CONFLICTING))
        self.assertEqual(finding.code, "duplicate_field")
        self.assertIn("description", parsed.values)

    def test_signatures_instructions_and_guide_outside_block_are_ignored(self):
        template = body()
        plain = "Service Area: 9\n" + template + "\nService Area: SIM\n-- \nCustomer: A Different Account"
        parsed = parse_email01(plain_text=plain)
        self.assertEqual(parsed.values["service_area"], "3 - CCTV")
        self.assertEqual(parsed.values["customer"], "")
        self.assertFalse(parsed.findings)

    def test_missing_repeated_and_malformed_boundaries_are_recognized(self):
        variants = (
            (body().replace(END, ""), "missing_submission_boundary"),
            (body().replace(BEGIN, ""), "missing_submission_boundary"),
            (body().replace(BEGIN, "").replace(END, ""), "missing_submission_boundary"),
            (body() + "\n" + body(), "invalid_submission_boundaries"),
            (body().replace(BEGIN, "BEGIN EMAIL-01"), "invalid_submission_boundaries"),
            ("[BEGIN EMAIL01]", "invalid_submission_boundaries"),
            (f"{END}\n{BEGIN}\n{END}", "invalid_submission_boundaries"),
        )
        for text, code in variants:
            with self.subTest(code=code, text=text[:30]):
                parsed = parse_email01(plain_text=text)
                self.assertTrue(parsed.recognized)
                self.assertIn(code, finding_codes(parsed))
        self.assertIn("missing_submission_boundary", finding_codes(
            parse_email01(subject="EMAIL-01 | Request", plain_text="Hello")
        ))

    def test_quoted_blocks_are_excluded_in_plain_text_and_html(self):
        quoted = "\n".join("> " + line for line in body().splitlines())
        self.assertFalse(parse_email01(plain_text=quoted).recognized)
        self.assertFalse(parse_email01(html=f"<blockquote>{as_html(body())}</blockquote>").recognized)
        parsed = parse_email01(
            plain_text=body(service_area="1") + "\nOn Tuesday, Alex wrote:\n" + quoted,
            html=f'{as_html(body(service_area="1"))}<div class="gmail_quote">{as_html(body())}</div>',
        )
        self.assertEqual(parsed.values["service_area"], "1")
        self.assertFalse(parsed.findings)

    def test_forwarded_blocks_and_hidden_html_do_not_supply_current_values(self):
        examples = (
            {"plain_text": "FYI\n---------- Forwarded message ---------\n" + body()},
            {"plain_text": "From: Alex\nSent: Today\nTo: someone\nSubject: Outage\n" + body()},
            {"html": f'<div id="divRplyFwdMsg">Forward details</div>{as_html(body())}'},
            {"html": f'<div style="display: none">{as_html(body())}</div>'},
        )
        for parts in examples:
            with self.subTest(parts=parts):
                self.assertFalse(parse_email01(**parts).recognized)
        result = parse_email01(subject="Fwd: EMAIL-01 | Request", plain_text=body())
        self.assertEqual(finding_codes(result), {"forwarded_submission_unverified"})
        self.assertEqual(result.values, {})

    def test_conflicting_mime_carries_only_agreed_fields(self):
        parsed = parse_email01(plain_text=body(service_area="1"), html=as_html(body(service_area="3")))
        self.assertEqual(finding_codes(parsed), {"mime_representations_conflict"})
        self.assertNotIn("service_area", parsed.values)
        self.assertEqual(parsed.values["request_type"], "Fault Report")
        paired_with_malformed = parse_email01(plain_text=body(), html=as_html(body().replace(END, "")))
        self.assertIn("mime_representations_conflict", finding_codes(paired_with_malformed))

    def test_size_and_line_limits_are_safe_findings(self):
        for plain in (body() + "x" * MAX_BODY_LENGTH, body() + "\nline" * MAX_BODY_LINES):
            with self.subTest(length=len(plain)):
                parsed = parse_email01(plain_text=plain)
                self.assertEqual(finding_codes(parsed), {"submission_body_limit"})
                self.assertEqual(parsed.values, {})

    def test_partial_parser_and_merge_keep_omitted_or_blank_values(self):
        original = parse_email01(plain_text=body(business_impact="Existing impact", service_area="2 - CCTV"))
        reply = parse_email01(plain_text="Service Area: 3\nBusiness Impact:\n> Service Area: 2", partial=True)
        combined = merge_submission_fields(original, reply)
        self.assertEqual(combined.values["business_impact"], "Existing impact")
        self.assertEqual(combined.values["service_area"], "3")
        self.assertNotIn("service_area_selection_conflict", finding_codes(combined))


class TestEmail01Validation(TestCase):
    def validate(self, submission=None, **kwargs):
        defaults = {
            "receiving": (GENERAL.account, GENERAL.folder), "enrollment": GENERAL, "sender": SENDER,
            "entitlements": tuple(ServiceEntitlement("customer-1", area, True) for area in GENERAL.service_areas),
        }
        if submission is None:
            submission = parse_email01(plain_text=body())
        return validate_email01(submission, **(defaults | kwargs))

    def submitted(self, **values):
        return parse_email01(plain_text=body(**values))

    def test_complete_fault_report_maps_existing_ticket_fields(self):
        result = self.validate(self.submitted(customer="example distribution", equipment="Loading bay cameras"))
        self.assertEqual(result.outcome, Outcome.COMPLETE)
        self.assertEqual(result.ticket_fields["ticket_type"], "Faults")
        self.assertEqual(result.ticket_fields["custom_service_area"], "CCTV")
        self.assertEqual(result.ticket_fields["customer"], "helpdesk-customer-1")
        self.assertEqual(result.ticket_fields["custom_customer"], "customer-1")
        self.assertEqual(result.ticket_fields["contact"], "contact-1")
        self.assertIn("Business Impact: Security", result.ticket_fields["description"])
        self.assertIn("Contact Person: Alex Morgan", result.ticket_fields["description"])
        self.assertNotIn("priority", result.ticket_fields)
        self.assertNotIn("custom_severity", result.ticket_fields)

    def test_service_request_maps_other_subtype_without_overwriting_area(self):
        result = self.validate(self.submitted(request_type="Service Request", service_area="Telephone",
                                              business_impact="", required_by="2027-01-19",
                                              contact_person="Alternate Person"))
        self.assertEqual(result.outcome, Outcome.COMPLETE)
        self.assertEqual(result.ticket_fields["ticket_type"], "Service Request")
        self.assertEqual(result.ticket_fields["custom_request_type"], "Other")
        self.assertEqual(result.ticket_fields["custom_service_area"], "PABX")
        self.assertEqual(result.ticket_fields["custom_due_date"], "2027-01-19")
        self.assertEqual(result.ticket_fields["contact"], "contact-1")
        self.assertIn("Alternate Person", result.ticket_fields["description"])

    def test_unedited_request_type_and_service_area_remain_incomplete(self):
        result = self.validate(self.submitted(request_type="Fault Report / Service Request", service_area="6"))
        self.assertEqual(result.outcome, Outcome.INCOMPLETE)
        self.assertEqual(finding_codes(result), {"request_type_required", "service_area_unresolved"})
        self.assertIsNone(result.ticket_fields)

    def test_fault_requires_description_and_impact_and_retains_other_values(self):
        result = self.validate(self.submitted(description="", business_impact="", additional_information="Useful note"))
        self.assertEqual(result.outcome, Outcome.INCOMPLETE)
        self.assertEqual(finding_codes(result), {"description_required", "business_impact_required"})
        self.assertEqual(result.accepted_values["additional_information"], "Useful note")
        self.assertEqual(result.accepted_values["service_area"], "CCTV")
        self.assertIsNone(result.ticket_fields)

    def test_invalid_date_is_a_field_finding(self):
        for value in ("2027-02-29", "01/02/2027", "20270102", "2027-2-01"):
            with self.subTest(value=value):
                result = self.validate(self.submitted(required_by=value))
                self.assertEqual(result.outcome, Outcome.INVALID)
                self.assertEqual(finding_codes(result), {"invalid_required_by"})
                self.assertEqual(result.accepted_values["service_area"], "CCTV")

    def test_ordinary_optional_fields_can_be_blank_without_a_contact_phone(self):
        sender = replace(SENDER, relationships=(replace(CUSTOMER, callback_number="", contact_name=""),))
        self.assertEqual(self.validate(sender=sender).outcome, Outcome.COMPLETE)
        self.assertEqual(
            self.validate(sender=sender, requirements=Requirements(callback_number=True)).outcome, Outcome.INCOMPLETE,
        )
        result = self.validate(sender=sender, requirements=Requirements(
            location=True, equipment_description=True, callback_number=True,
        ))
        self.assertEqual(finding_codes(result), {"location_required", "equipment_required", "contact_number_required"})

    def test_dispatch_anchor_reuses_point_asset_and_terminal_campus_rules(self):
        requirement = Requirements(dispatch_anchor=True)
        for context in (FAULT_POINT, replace(CAMPUS, fault_asset="link-1", fault_category="Links"),
                        replace(CAMPUS, terminal_campus=True)):
            with self.subTest(context=context):
                self.assertEqual(self.validate(self.submitted(location=context.label), locations=(context,),
                                               requirements=requirement).outcome, Outcome.COMPLETE)
        no_anchor = self.validate(self.submitted(location=CAMPUS.label), locations=(CAMPUS,), requirements=requirement)
        self.assertEqual(finding_codes(no_anchor), {"dispatch_anchor_required"})

    def test_verified_location_and_equipment_are_scoped(self):
        permitted = EquipmentFact("customer-1", "point-1", "asset-safe", "Camera A", "Customer-safe", "Selectable")
        hidden = replace(permitted, name="asset-internal", customer_visibility="Internal")
        foreign = replace(permitted, erp_customer="customer-2", name="asset-foreign")
        result = self.validate(self.submitted(location=FAULT_POINT.label, equipment="Camera A"),
                               locations=(FAULT_POINT, OTHER_LOCATION), equipment=(permitted, hidden, foreign))
        self.assertEqual(result.outcome, Outcome.COMPLETE)
        self.assertEqual(result.ticket_fields["custom_site_group"], "campus-1")
        self.assertEqual(result.ticket_fields["custom_affected_equipment"], "asset-safe")
        wrong_site = self.validate(self.submitted(location=OTHER_LOCATION.label, equipment="Camera A"),
                                   locations=(FAULT_POINT, OTHER_LOCATION), equipment=(permitted, foreign))
        self.assertEqual(wrong_site.outcome, Outcome.INVALID)
        self.assertIn("location_unresolved", finding_codes(wrong_site))
        self.assertIsNone(wrong_site.ticket_fields)
        self.assertNotIn("campus-2", repr(wrong_site))
        self.assertNotIn("asset-foreign", repr(wrong_site))

    def test_location_requires_unique_match_and_default_is_owned(self):
        duplicate = replace(FAULT_POINT, campus="other-owned-campus", site="point-3")
        result = self.validate(self.submitted(location=FAULT_POINT.label), locations=(FAULT_POINT, duplicate))
        self.assertEqual(finding_codes(result), {"location_ambiguous"})
        result = self.validate(locations=(replace(CAMPUS, is_default=True), replace(OTHER_LOCATION, is_default=True)))
        self.assertEqual(result.ticket_fields["custom_site_group"], "campus-1")

    def test_unknown_unverified_or_conflicting_customer_goes_to_private_triage(self):
        cases = (
            (None, "", "sender_unverified"),
            (replace(SENDER, relationships=()), "", "customer_relationship_unresolved"),
            (SENDER, "another customer", "customer_declaration_conflicts"),
        )
        for sender, declared, code in cases:
            with self.subTest(code=code):
                result = self.validate(self.submitted(customer=declared, service_area="Not sure",
                                                      description="Camera recording"), sender=sender)
                self.assertEqual(result.outcome, Outcome.PRIVATE_IDENTITY_TRIAGE)
                self.assertTrue(result.requires_private_triage)
                self.assertEqual(result.accepted_values, {})
                self.assertEqual(finding_codes(result), {code})
                self.assertIsNone(result.findings[0].suggestion)

    def test_customer_declaration_cannot_select_between_multiple_relationships(self):
        alternate = replace(CUSTOMER, erp_customer="customer-2", hd_customer="helpdesk-customer-2")
        sender = replace(SENDER, relationships=(CUSTOMER, alternate))
        result = self.validate(self.submitted(customer="Example Distribution"), sender=sender)
        self.assertEqual(result.outcome, Outcome.PRIVATE_IDENTITY_TRIAGE)
        self.assertEqual(finding_codes(result), {"customer_relationship_ambiguous"})

    def test_shared_or_delegated_contact_requires_explicit_authority(self):
        shared = replace(SENDER, relationships=(CUSTOMER, replace(CUSTOMER, contact="contact-2")))
        self.assertEqual(self.validate(sender=shared).outcome, Outcome.PRIVATE_IDENTITY_TRIAGE)
        delegated = replace(shared, authorized_contact="contact-2")
        self.assertEqual(self.validate(sender=delegated).ticket_fields["contact"], "contact-2")
        self.assertEqual(self.validate(sender=replace(shared, authorized_contact="unknown")).outcome,
                         Outcome.PRIVATE_IDENTITY_TRIAGE)

    def test_unenrolled_account_or_folder_is_outside_managed_scope(self):
        for options in ({"receiving": (GENERAL.account, "Wrong folder")}, {"receiving": ("Other", "INBOX")},
                        {"enrollment": None}):
            with self.subTest(options=options):
                self.assertEqual(self.validate(**options).outcome, Outcome.OUTSIDE_MANAGED_SCOPE)
        self.assertEqual(self.validate(parse_email01(plain_text="Ordinary native mail")).outcome, Outcome.OUTSIDE_MANAGED_SCOPE)

    def test_dedicated_mailbox_derives_missing_not_sure_and_matching_selection(self):
        for selection in ("", "6", "3 - Security Cameras"):
            with self.subTest(selection=selection):
                result = self.validate(self.submitted(service_area=selection), enrollment=DEDICATED,
                                       receiving=(DEDICATED.account, DEDICATED.folder))
                self.assertEqual(result.outcome, Outcome.COMPLETE)
                self.assertEqual(result.ticket_fields["custom_service_area"], "CCTV")

    def test_dedicated_mailbox_does_not_override_conflict_or_invalid_selection(self):
        for selection, code in (("4", "mailbox_service_area_conflict"), ("network", "invalid_service_area_selection"),
                                ("2 - CCTV", "service_area_selection_conflict")):
            with self.subTest(selection=selection):
                result = self.validate(self.submitted(service_area=selection), enrollment=DEDICATED,
                                       receiving=(DEDICATED.account, DEDICATED.folder))
                self.assertEqual(result.outcome, Outcome.INVALID)
                self.assertEqual(finding_codes(result), {code})
                self.assertNotIn("service_area", result.accepted_values)

    def test_general_mailbox_suggestions_are_advisory_and_ambiguous_terms_stay_blank(self):
        cases = (
            ("Telephone extension required", "PABX"), ("Internet outage at the office", "Internet Connection"),
            ("Camera recording unavailable", "CCTV"), ("SIM card stopped working", "SIM"),
            ("Internet outage and SIM card problem", None), ("Network is down", None),
        )
        for description, expected in cases:
            with self.subTest(description=description):
                result = self.validate(self.submitted(service_area="Not sure", description=description))
                self.assertEqual(result.outcome, Outcome.INCOMPLETE)
                finding, = result.findings
                self.assertEqual((finding.code, finding.suggestion), ("service_area_unresolved", expected))
                self.assertNotIn("service_area", result.accepted_values)
                self.assertIsNone(result.ticket_fields)
        result = self.validate(self.submitted(service_area="2", description="Camera recording issue"))
        self.assertEqual(result.ticket_fields["custom_service_area"], "Internet Connection")

    def test_entitlement_distinguishes_allowed_denied_unresolved_and_conflicting(self):
        allow = ServiceEntitlement("customer-1", "CCTV", True)
        deny = replace(allow, allowed=False)
        self.assertEqual(self.validate(entitlements=(allow,)).outcome, Outcome.COMPLETE)
        for rules, code in (
            ((deny,), "service_entitlement_denied"), ((), "service_entitlement_unresolved"),
            ((replace(allow, erp_customer="customer-2"),), "service_entitlement_unresolved"),
            ((allow, deny), "service_entitlement_conflicting"),
        ):
            with self.subTest(code=code):
                result = self.validate(entitlements=rules)
                self.assertEqual(result.outcome, Outcome.SERVICE_ENTITLEMENT)
                self.assertEqual(finding_codes(result), {code})
                self.assertTrue(result.requires_private_triage)
                self.assertNotIn("service_area", result.accepted_values)
                self.assertIsNone(result.ticket_fields)

    def test_campus_entitlement_requires_exact_owned_campus_and_specific_rules_win(self):
        allow_campus = ServiceEntitlement("customer-1", "CCTV", True, "campus-1")
        deny_customer = replace(allow_campus, allowed=False, campus=None)
        missing = self.validate(entitlements=(allow_campus, deny_customer))
        self.assertEqual(missing.outcome, Outcome.SERVICE_ENTITLEMENT)
        self.assertFalse(missing.requires_private_triage)
        self.assertEqual(finding_codes(missing), {"location_required_for_entitlement"})
        for location, expected in (
            (CAMPUS, Outcome.COMPLETE),
            (replace(CAMPUS, campus="different-owned-campus"), Outcome.SERVICE_ENTITLEMENT),
        ):
            with self.subTest(location=location):
                result = self.validate(self.submitted(location=location.label), locations=(location,),
                                       entitlements=(allow_campus, deny_customer))
                self.assertEqual(result.outcome, expected)

    def test_data_request_requires_specialized_workflow_and_never_returns_ticket_fields(self):
        result = self.validate(self.submitted(request_type="Service Request", service_area="5"), entitlements=())
        self.assertEqual(result.outcome, Outcome.SPECIALIZED_WORKFLOW)
        self.assertIn("authenticated_data_request_workflow_required", finding_codes(result))
        self.assertIsNone(result.ticket_fields)
        fault = self.validate(self.submitted(service_area="Data Request"))
        self.assertEqual(fault.outcome, Outcome.INVALID)
        self.assertIn("data_request_requires_service_request", finding_codes(fault))

    def test_recognized_additional_areas_require_explicit_pilot_and_entitlement_scope(self):
        for area in ("Routing", "Faults", "Quotes & Site Surveys", "Other"):
            with self.subTest(area=area):
                parsed = self.submitted(service_area=area)
                self.assertEqual(self.validate(parsed).outcome, Outcome.SERVICE_AREA_OUTSIDE_PILOT)
                enabled = replace(GENERAL, service_areas=GENERAL.service_areas | {area})
                entitlement = ServiceEntitlement("customer-1", area, True)
                self.assertEqual(self.validate(parsed, enrollment=enabled,
                                               entitlements=(entitlement,)).ticket_fields["custom_service_area"], area)

    def test_indeterminate_oversized_enrolled_submission_is_held(self):
        parsed = parse_email01(plain_text="x" * MAX_BODY_LENGTH + "\n" + body())
        self.assertFalse(parsed.recognized)
        self.assertEqual(finding_codes(parsed), {"submission_body_limit"})
        result = self.validate(parsed)
        self.assertEqual(result.outcome, Outcome.INVALID)
        self.assertTrue(result.requires_private_triage)
        self.assertIsNone(result.ticket_fields)
        self.assertEqual(self.validate(parsed, enrollment=None).outcome, Outcome.OUTSIDE_MANAGED_SCOPE)

    def test_entitled_campus_does_not_authorize_a_foreign_campus_label(self):
        allow = ServiceEntitlement("customer-1", "CCTV", True, OTHER_LOCATION.campus)
        result = self.validate(self.submitted(location=OTHER_LOCATION.label),
                               locations=(OTHER_LOCATION,), entitlements=(allow,))
        self.assertEqual(result.outcome, Outcome.INVALID)
        self.assertEqual(finding_codes(result), {"location_unresolved"})
        self.assertIsNone(result.ticket_fields)

    def test_invalid_dedicated_configuration_cannot_create_a_canonical_candidate(self):
        enrollment = replace(DEDICATED, dedicated_service_area="Unknown",
                             service_areas=DEDICATED.service_areas | {"Unknown"})
        result = self.validate(self.submitted(service_area="6"), enrollment=enrollment,
                               receiving=(enrollment.account, enrollment.folder))
        self.assertEqual(result.outcome, Outcome.INVALID)
        self.assertEqual(finding_codes(result), {"mailbox_service_area_unresolved"})
        self.assertTrue(result.requires_private_triage)

    def test_contact_number_uses_trusted_record_or_preserves_supplied_callback(self):
        required = Requirements(callback_number=True)
        from_record = self.validate(requirements=required)
        self.assertEqual(from_record.accepted_values["contact_number"], CUSTOMER.callback_number)
        from_message = self.validate(self.submitted(contact_number="+27 11 555 0144 ext. 7"), requirements=required)
        self.assertEqual(from_message.outcome, Outcome.COMPLETE)
        self.assertEqual(from_message.accepted_values["contact_number"], "+27 11 555 0144 ext. 7")
        self.assertEqual(from_message.ticket_fields["contact"], CUSTOMER.contact)
        invalid = self.validate(self.submitted(contact_number="---"), requirements=required)
        self.assertEqual(finding_codes(invalid), {"invalid_contact_number"})

    def test_structural_failures_are_not_completed_by_dedicated_mailbox(self):
        text = body(service_area="6").replace(END, "")
        result = self.validate(parse_email01(plain_text=text), enrollment=DEDICATED,
                               receiving=(DEDICATED.account, DEDICATED.folder))
        self.assertEqual(result.outcome, Outcome.INCOMPLETE)
        self.assertIn("missing_submission_boundary", finding_codes(result))
        self.assertIsNone(result.ticket_fields)

    def test_conflicting_or_unreadable_partial_replies_preserve_findings(self):
        earlier = self.submitted()
        replies = (
            ("Service Area: 1\nService Area: 3", "duplicate_field"),
            ("x" * (MAX_BODY_LENGTH + 1), "submission_body_limit"),
        )
        for text, code in replies:
            with self.subTest(code=code):
                parsed_reply = parse_email01(plain_text=text, partial=True)
                combined = merge_submission_fields(earlier, parsed_reply)
                self.assertEqual(combined.values["service_area"], earlier.values["service_area"])
                result = self.validate(combined)
                self.assertEqual(result.outcome, Outcome.INVALID)
                self.assertIn(code, finding_codes(result))
                self.assertIsNone(result.ticket_fields)

    def test_candidate_can_be_revalidated_after_authorized_partial_reply(self):
        earlier = self.submitted(service_area="6", business_impact="")
        first = self.validate(earlier)
        self.assertEqual(first.outcome, Outcome.INCOMPLETE)
        reply = parse_email01(plain_text="Service Area: 3\nBusiness Impact: Site monitoring interrupted.", partial=True)
        updated = merge_submission_fields(earlier, reply)
        result = self.validate(updated)
        self.assertEqual(result.outcome, Outcome.COMPLETE)
        self.assertEqual(result.accepted_values["description"], first.accepted_values["description"])

    def test_parse_resolve_and_revalidate_have_no_application_mutation_path(self):
        with (
            patch.object(frappe, "db", Mock(side_effect=AssertionError("Unexpected database access"))) as db,
            patch.object(frappe, "get_doc") as get_doc,
            patch.object(frappe, "new_doc") as new_doc,
            patch.object(frappe, "sendmail") as sendmail,
            patch.object(frappe, "enqueue") as enqueue,
        ):
            first = self.submitted()
            reply = parse_email01(plain_text="Additional Information: New note", partial=True)
            result = self.validate(merge_submission_fields(first, reply))
        self.assertEqual(result.outcome, Outcome.COMPLETE)
        self.assertEqual(db.mock_calls, [])
        for side_effect in (get_doc, new_doc, sendmail, enqueue):
            side_effect.assert_not_called()

    def test_read_verified_sender_reuses_both_exact_contact_sources_and_customer_bridge(self):
        def rows(doctype, filters, **kwargs):
            if doctype == "Contact":
                self.assertEqual(filters, {"email_id": SENDER.address})
                return ["direct-contact"]
            if doctype == "Contact Email":
                self.assertEqual(filters, {"email_id": SENDER.address})
                return ["child-contact", "direct-contact"]
            if doctype == "Dynamic Link":
                link_doctype, link_name = {
                    "direct-contact": ("HD Customer", "helpdesk-customer-1"),
                    "child-contact": ("Customer", "customer-2"),
                }[filters["parent"]]
                return [SimpleNamespace(link_doctype=link_doctype, link_name=link_name)]
            if doctype == "Contact Phone":
                return []
            if doctype == "HD Customer":
                return ["helpdesk-" + filters["custom_erp_customer"]]
            self.fail(f"Unexpected read of {doctype}")

        def get_value(doctype, name, fields, **kwargs):
            if doctype == "Contact":
                return SimpleNamespace(full_name="Contact Person", phone="", mobile_no="")
            if doctype == "HD Customer":
                return name.removeprefix("helpdesk-")
            if doctype == "Customer":
                return "Customer " + name[-1]
            self.fail(f"Unexpected read of {doctype}")

        with patch.object(frappe, "db", Mock()) as db, patch.object(frappe, "get_all", side_effect=rows):
            db.get_value.side_effect = get_value
            sender = read_verified_sender(SENDER.address)
            delegated = read_verified_sender(SENDER.address, authorized_contact="direct-contact")
            self.assertTrue(all(call[0] == "get_value" for call in db.mock_calls))
        self.assertEqual({item.contact for item in sender.relationships}, {"direct-contact", "child-contact"})
        self.assertEqual(self.validate(sender=sender).outcome, Outcome.PRIVATE_IDENTITY_TRIAGE)
        self.assertEqual(self.validate(sender=delegated).ticket_fields["contact"], "direct-contact")
