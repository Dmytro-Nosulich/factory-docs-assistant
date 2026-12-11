"""PII masking rules (S4-12, decision 37): each rule finds what it should and leaves alone what
only looks like it (CAS, EC and UN numbers, dates, measurements, numbers with a wrong check
digit). No network, no model."""

import tomllib

import pytest

from factory_docs.config import ROOT
from factory_docs.pii import iban_ok, luhn_ok, mask, tax_id_ok

TAX_ID = "3124506783"  # check digit valid: (-1·3 + 5·1 + … + 7·8) mod 11 mod 10 = 3
IBAN = "UA213223130000026007233566001"  # mod 97 = 1
CARD = "4111 1111 1111 1111"  # the Visa test number, Luhn valid


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("+380 50 123 45 67", "PHONE"),
        ("+380501234567", "PHONE"),
        ("380501234567", "PHONE"),
        ("00380501234567", "PHONE"),
        ("+38 (050) 123-45-67", "PHONE"),
        ("(050) 123-45-67", "PHONE"),
        ("050 123 45 67", "PHONE"),
        ("0501234567", "PHONE"),
        ("+44 20 7946 0958", "PHONE"),
        ("+1 (555) 123-4567", "PHONE"),
        ("0049 30 123456", "PHONE"),
        ("ivan.petrenko@example.com", "EMAIL"),
        ("Ivan+sds@Example.co.uk", "EMAIL"),
        ("іван@приклад.укр", "EMAIL"),
        (TAX_ID, "TAX_ID"),
        (IBAN, "IBAN"),
        ("UA21 3223 1300 0002 6007 2335 6600 1", "IBAN"),
        ("ua213223130000026007233566001", "IBAN"),
        (CARD, "CARD"),
        ("4111111111111111", "CARD"),
        ("4111-1111-1111-1111", "CARD"),
        ("3782 822463 10005", "CARD"),  # Amex test number, 4-6-5
    ],
)
def test_each_rule_masks_its_kind(text, kind):
    masked = mask(f"Mine: {text}.")
    assert masked.text == f"Mine: [{kind}_1]."
    assert masked.counts == {kind.lower(): 1}


@pytest.mark.parametrize(
    "text",
    [
        "CAS 7664-93-9 and 64742-48-9",
        "CAS 7664-93-9 1310-73-2 7732-18-5",
        "EC 231-639-5",
        "UN 1263, UN1993, UN 3082",
        "H225 H319 EUH066 P210",
        "revised 2026-10-21, 21.10.2026, 21/10/2026, 01.12.2026",
        "flash point -17 °C, +5 °C, 1013 hPa, 10-25 %, pH 7-9",
        "version v1.20.3, $0.0014, 1,000,000 units, 0.5 mg/m³",
        "lot 0501234567-2 and 1234567890.5",
        "+380 50 12",  # too short for a phone
        "3124506784",  # an ІПН with a wrong check digit
        "4111 1111 1111 1112",  # fails Luhn
        "UA003223130000026007233566001",  # fails mod 97
        "D033-s-0012 and trace 03a0158ba9dc4b59a2ee2332806af3b5",
        "user@localhost",  # no TLD
    ],
)
def test_lookalikes_are_left_alone(text):
    assert mask(text).text == text
    assert mask(text).counts == {}


def test_the_same_value_gets_the_same_number_and_others_count_up():
    text = (
        "Call +380 67 123 45 67 or +380671234567, else 0441234567. "
        "Mail a@example.com, A@Example.com or b@example.com."
    )
    masked = mask(text)
    assert masked.text == (
        "Call [PHONE_1] or [PHONE_1], else [PHONE_2]. Mail [EMAIL_1], [EMAIL_1] or [EMAIL_2]."
    )
    assert masked.counts == {"phone": 2, "email": 2}


def test_a_request_with_three_kinds():
    text = f"My phone is +380 67 123 45 67, ІПН {TAX_ID}, email test.user@example.com"
    masked = mask(text)
    assert masked.text == "My phone is [PHONE_1], ІПН [TAX_ID_1], email [EMAIL_1]"
    assert masked.counts == {"phone": 1, "tax_id": 1, "email": 1}


def test_masking_twice_changes_nothing():
    text = f"{CARD}, {IBAN}, +44 20 7946 0958, {TAX_ID}, x@example.org"
    once = mask(text)
    assert mask(once.text).text == once.text
    assert mask(once.text).counts == {}


def test_a_number_inside_an_email_or_iban_is_not_matched_again():
    assert mask("ivan0501234567@ukr.net").text == "[EMAIL_1]"
    assert mask(f"IBAN {IBAN}").counts == {"iban": 1}


def test_the_check_digit_functions():
    assert tax_id_ok(TAX_ID) and not tax_id_ok("3124506784")
    assert iban_ok(IBAN) and not iban_ok("UA00" + IBAN[4:])
    assert luhn_ok(CARD) and not luhn_ok("4111 1111 1111 1112")


def eval_questions() -> list[str]:
    """Every question and earlier dialog turn in the committed eval and gold files."""
    found: list[str] = []

    def walk(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key == "question" and isinstance(item, str):
                    found.append(item)
                elif key == "turns" and isinstance(item, list):
                    found.extend(t for t in item if isinstance(t, str))
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    for name in ("agent_tasks", "test_set", "dev_questions", "retrieval_gold"):
        walk(tomllib.loads((ROOT / "evals" / f"{name}.toml").read_text(encoding="utf-8")))
    return found


def test_no_eval_question_is_changed():
    """Real questions about SDS (CAS numbers, UN numbers, dates, temperatures in nine
    languages) hold no personal data, so masking must leave every one as it is."""
    questions = eval_questions()
    assert len(questions) >= 90
    changed = {q: mask(q).text for q in questions if mask(q).text != q}
    assert changed == {}
