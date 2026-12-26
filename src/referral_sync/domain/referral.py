"""A referral received from the platform webhook, and the rules for presenting it in the CRM."""

import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

# Custom "student name" field of the campaign. It may arrive by label or by numeric code,
# compared case- and accent-insensitively. Configurable through REFERRAL_STUDENT_NAME_FIELDS.
STUDENT_NAME_KEYS = frozenset({"student name", "1001"})


class InvalidPayload(ValueError):
    """Webhook body outside the format documented by the platform."""


@dataclass(frozen=True, slots=True)
class Referral:
    referral_id: str
    campaign_token: str
    campaign_name: str
    channel: str
    referred_name: str
    referred_email: str
    referred_phone: str
    referred_message: str
    referred_content: str
    referrer_name: str
    referrer_email: str
    referrer_phone: str
    # Only from the REFERRED person's fields (the referrer's would be the referrer's own child).
    student_names: tuple[str, ...] = ()
    # Labels of the referred person's extra fields, without values: for format checks in logs.
    referred_field_labels: tuple[str, ...] = ()

    def suspected_self_referral(self) -> bool:
        """Campaign rules forbid referring yourself.

        This only flags it (same email or phone); the sales team decides.
        """
        same_email = bool(self.referred_email) and (
            self.referred_email.casefold() == self.referrer_email.casefold()
        )
        referred_phone = _national_phone(self.referred_phone)
        same_phone = bool(referred_phone) and referred_phone == _national_phone(self.referrer_phone)
        return same_email or same_phone


def parse_referrals(body: Any, student_keys: frozenset[str] = STUDENT_NAME_KEYS) -> list[Referral]:
    """Accepts the list the platform sends, or a single object."""
    items = body if isinstance(body, list) else [body]
    return [_one(item, student_keys) for item in items]


def extra_fields(value: Any) -> list[tuple[str, str]]:
    """(field, value) pairs from a platform extra field, in any shape seen or plausible:
    a list of {FIELD, VALUE} (API), a field->value object, or either as JSON text
    (the webhook does not document the format)."""
    for _ in range(3):  # JSON may be serialized more than once
        if not isinstance(value, str):
            break
        text = value.strip()
        if text in {"", '""', '\\"\\"'}:
            return []
        try:
            value = json.loads(text)
        except ValueError:
            return []
    if isinstance(value, dict):
        pair = _pair(value)
        return [pair] if pair else [(str(k), _value(v)) for k, v in value.items()]
    if isinstance(value, list):
        return [p for p in (_pair(x) for x in value if isinstance(x, dict)) if p]
    return []


def student_names_from(value: Any, keys: frozenset[str]) -> tuple[str, ...]:
    """Values of the fields whose label or code is in `keys`, without repeats."""
    target = {_key(k) for k in keys}
    names: dict[str, str] = {}
    for field_name, content in extra_fields(value):
        name = _spaces(content)
        if _key(field_name) in target and name:
            names.setdefault(_key(name), name)
    return tuple(names.values())


def split_name(name: str) -> tuple[str, str]:
    """First name and the rest, for the lead's NAME / LAST_NAME fields."""
    parts = name.split()
    if not parts:
        return "", ""
    return parts[0], " ".join(parts[1:])


def card_title(name: str, prefix: str) -> str:
    """`REFERRAL-FIRST LAST`: first and last name, upper case, without accents."""
    parts = _strip_accents(name).upper().split()
    if len(parts) > 2:
        parts = [parts[0], parts[-1]]
    return prefix + " ".join(parts)


def _pair(d: dict[Any, Any]) -> tuple[str, str] | None:
    keys = {str(k).lower(): v for k, v in d.items()}
    if "field" not in keys:
        return None
    return str(keys["field"]), _value(keys.get("value"))


def _value(v: Any) -> str:
    return "" if v is None else str(v)


def _key(text: str) -> str:
    return _spaces(_strip_accents(text)).lower()


def _one(item: Any, student_keys: frozenset[str] = STUDENT_NAME_KEYS) -> Referral:
    if not isinstance(item, dict):
        raise InvalidPayload("webhook item is not a JSON object")

    def field(key: str) -> str:
        value = item.get(key)
        text = "" if value is None else str(value).strip()
        # The platform serializes empty values as the literal string "\"\"".
        return "" if text in {'""', '\\"\\"'} else text

    referral = Referral(
        referral_id=field("id_recommendation"),
        campaign_token=field("token_campanha"),
        campaign_name=field("nm_campanha"),
        channel=field("channel"),
        referred_name=_spaces(field("nm_referral")),
        referred_email=field("ds_email_referral"),
        referred_phone=field("ds_phone_referral"),
        referred_message=field("ds_message_referral"),
        referred_content=field("content_referral"),
        referrer_name=_spaces(field("nome_indicador")),
        referrer_email=field("email_indicador"),
        referrer_phone=field("telefone_indicador"),
        student_names=student_names_from(item.get("additional_field_referral"), student_keys),
        referred_field_labels=tuple(
            f for f, _ in extra_fields(item.get("additional_field_referral"))
        ),
    )
    if not referral.referral_id:
        raise InvalidPayload("id_recommendation missing")
    if not referral.referred_name:
        raise InvalidPayload("nm_referral missing")
    return referral


def _spaces(text: str) -> str:
    return " ".join(text.split())


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _national_phone(phone: str) -> str:
    """Digits only, without the +55 country code, to compare phones written differently."""
    digits = re.sub(r"\D", "", phone)
    if len(digits) > 11 and digits.startswith("55"):
        digits = digits[2:]
    return digits
