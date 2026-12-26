import json

import pytest

from referral_sync.domain.referral import (
    STUDENT_NAME_KEYS,
    InvalidPayload,
    Referral,
    card_title,
    parse_referrals,
    split_name,
    student_names_from,
)

# Synthetic data only. Never use a real payload here (it contains personal data).
PAYLOAD = {
    "id_recommendation": "REC123",
    "nm_campanha": "Spring Referral Campaign",
    "token_campanha": "campaign-token",
    "nome_indicador": "Carlos Pereira",
    "content_indicador": "",
    "additional_field_indicator": "",
    "email_indicador": "carlos@example.com",
    "telefone_indicador": "11988887777",
    "channel": "WhatsApp",
    "nm_referral": "  maria da conceição souza ",
    "ds_email_referral": "maria@example.com",
    "ds_phone_referral": "(11) 99999-0000",
    "ds_message_referral": "Interested in 6th grade",
    "content_referral": "",
    "additional_field_referral": "",
    "cd_order_id": "",
}


def test_parses_a_list_as_the_platform_sends_it() -> None:
    [r] = parse_referrals([PAYLOAD])
    assert r.referral_id == "REC123"
    assert r.campaign_token == "campaign-token"
    assert r.referred_name == "maria da conceição souza"
    assert r.referred_phone == "(11) 99999-0000"
    assert r.referrer_name == "Carlos Pereira"
    assert r.channel == "WhatsApp"


def test_accepts_a_single_object() -> None:
    assert len(parse_referrals(PAYLOAD)) == 1


@pytest.mark.parametrize("missing", ["id_recommendation", "nm_referral"])
def test_missing_required_field_is_invalid(missing: str) -> None:
    with pytest.raises(InvalidPayload):
        parse_referrals([{**PAYLOAD, missing: " "}])


def test_payload_that_is_not_an_object_is_invalid() -> None:
    with pytest.raises(InvalidPayload):
        parse_referrals(["text"])


def test_escaped_empty_values_become_empty() -> None:
    # The platform sends empty fields as the literal string "\"\"".
    [r] = parse_referrals([{**PAYLOAD, "content_referral": '""'}])
    assert r.referred_content == ""


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Maria da Conceição Souza", ("Maria", "da Conceição Souza")),
        ("Maria", ("Maria", "")),
        ("  João   Silva  ", ("João", "Silva")),
    ],
)
def test_split_name(name: str, expected: tuple[str, str]) -> None:
    assert split_name(name) == expected


@pytest.mark.parametrize(
    ("name", "title"),
    [
        ("maria da conceição souza", "REFERRAL-MARIA SOUZA"),
        ("João", "REFERRAL-JOAO"),
        ("  ana   BEATRIZ lima ", "REFERRAL-ANA LIMA"),
    ],
)
def test_card_title_first_and_last_name_upper_case_without_accents(name: str, title: str) -> None:
    assert card_title(name, prefix="REFERRAL-") == title


def _r(**kw: str) -> Referral:
    [r] = parse_referrals([{**PAYLOAD, **kw}])
    return r


def test_self_referral_by_email() -> None:
    assert _r(ds_email_referral="CARLOS@example.com ").suspected_self_referral()


def test_self_referral_by_phone_ignores_mask_and_country_code() -> None:
    assert _r(ds_phone_referral="+55 (11) 98888-7777").suspected_self_referral()


def test_regular_referral_is_not_suspect() -> None:
    assert not _r().suspected_self_referral()


def test_empty_fields_do_not_trigger_self_referral() -> None:
    assert not _r(
        ds_email_referral="", email_indicador="", ds_phone_referral="", telefone_indicador=""
    ).suspected_self_referral()


# --- Student name (campaign custom field "Student name", code 1001) ----------------
# Only the REFERRED person's fields: the referrer's would be the referrer's own child.

FIELDS = [
    {"FIELD": "Mobile", "VALUE": "11999990000"},
    {"FIELD": "1000", "VALUE": "11999990000"},
    {"FIELD": "Student name", "VALUE": " Pedro  Souza "},
    {"FIELD": "1001", "VALUE": "Pedro Souza"},
]


@pytest.mark.parametrize(
    "value",
    [
        json.dumps(FIELDS),  # JSON text
        FIELDS,  # list of FIELD/VALUE
        {"Student name": "Pedro Souza", "Mobile": "11"},  # field -> value object
        json.dumps({"1001": "Pedro Souza"}),  # code only
        json.dumps(json.dumps(FIELDS)),  # JSON serialized twice
        [{"field": "student name", "value": "Pedro Souza"}],  # lower-case keys
    ],
)
def test_reads_student_name_from_the_referred_fields(value: object) -> None:
    [r] = parse_referrals([{**PAYLOAD, "additional_field_referral": value}])
    assert r.student_names == ("Pedro Souza",)


def test_referrer_fields_never_become_student_name() -> None:
    payload = {
        **PAYLOAD,
        "additional_field_indicator": json.dumps(FIELDS),
        "additional_field_referral": '""',
    }
    [r] = parse_referrals([payload])
    assert r.student_names == ()


@pytest.mark.parametrize("value", ['""', "", None, "loose text", "[1, 2]", {"Shift": "AM"}])
def test_no_student_name(value: object) -> None:
    [r] = parse_referrals([{**PAYLOAD, "additional_field_referral": value}])
    assert r.student_names == ()


def test_student_name_keys_are_configurable() -> None:
    payload = {**PAYLOAD, "additional_field_referral": {"Child": "Ana"}}
    [r] = parse_referrals([payload], student_keys=frozenset({"child"}))
    assert r.student_names == ("Ana",)


def test_extra_field_labels_for_logs_without_values() -> None:
    [r] = parse_referrals([{**PAYLOAD, "additional_field_referral": json.dumps(FIELDS)}])
    assert r.referred_field_labels == ("Mobile", "1000", "Student name", "1001")


def test_student_names_from_api_list() -> None:
    assert student_names_from(FIELDS, STUDENT_NAME_KEYS) == ("Pedro Souza",)
