"""Personal data (PII) masking, S4-12 (decision 37): our own rules, standard library only.

The service masks what a user types (a question, a job's questions, a feedback correction)
as soon as the request arrives, before the model call and before any trace, log, session,
memory, cache or outbox write. Everything after that point sees only the masks, so there is one
place to get right. The mask is one-way: no original is kept anywhere.

Rules, in the order they run (each replaces its spans before the next one looks, so a phone
inside an email or an IBAN is never matched twice):
1. IBAN UA: `UA` + 27 digits (spaces allowed), with the ISO 13616 mod-97 check.
2. Email: Unicode local part and domain, a letter TLD.
3. Card: 13-19 digits starting with 2-6, plain or in groups (4-4-4-4[-n], Amex 4-6-5),
   passing the Luhn check.
4. Phone:
   - Ukrainian full: `+380`, `380`, `00380` or `+38 (0XX)`, then 9 digits;
   - Ukrainian local: `0XX` then 7 digits (`(050) 123-45-67`, `0501234567`);
   - international: `+CC` or `00CC`, 8-15 digits in all (E.164).
   Separators are single spaces, hyphens and parentheses, never dots, so dates do not match.
5. ІПН (РНОКПП, the Ukrainian tax number): exactly 10 standalone digits whose last digit is the
   check digit `((-1, 5, 7, 9, 4, 6, 10, 5, 7) · d1..d9 mod 11) mod 10` (user's choice: no
   keyword needed).

Masks are `[EMAIL_1]`, `[PHONE_1]`, `[TAX_ID_1]`, `[IBAN_1]` and `[CARD_1]`, numbered per kind in
order of appearance; the same value gets the same number. A mask holds nothing a rule matches,
so masking twice changes nothing.

Not PII and left alone: CAS and EC numbers (hyphenated, short groups), UN numbers, H-codes,
dates, temperatures, concentrations, versions and prices. Known false positives: about 1 in 10
standalone 10-digit codes (a lot or article number) pass the ІПН check, and a toll-free
`0800 …` number is masked as a phone. Both only hide a number; neither exposes one. Names and
addresses are not detected.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass, field

D = "[0-9]"  # ASCII digits only; \\d would also match other scripts' digits
SEP = "[  \\-‐‑‒–]"  # space, no-break space, hyphen and dashes
# Not glued to a word, a plus, or a number written with . , / or - (a date, a CAS number).
START = r"(?<![\w+.,/\-])"
END = rf"(?!\w|[.,/\-]{D})"

# Card networks start with 2-6 (Mir and Mastercard 2, Amex 3, Visa 4, Mastercard 5, Discover
# and UnionPay 6), so a 00… phone or a 0/1/7-9 lot number is never a card.
CARD_FIRST = "[2-6]"

IBAN = re.compile(rf"(?<!\w)UA{D}{{2}}(?: ?{D}){{25}}(?!\w)", re.IGNORECASE)
EMAIL = re.compile(r"(?<![\w.%+\-])[\w.%+\-]+@[\w\-]+(?:\.[\w\-]+)*\.[^\W\d_]{2,}(?![\w\-])")
CARD = re.compile(
    START
    + rf"(?:{CARD_FIRST}{D}{{12,18}}"
    + rf"|{CARD_FIRST}{D}{{3}}({SEP}){D}{{4}}\1{D}{{4}}\1{D}{{1,7}}"
    + rf"|{CARD_FIRST}{D}{{3}}({SEP}){D}{{6}}\2{D}{{5}})"
    + END
)
PHONE_UA = re.compile(
    rf"(?<![\w+])(?:\+|00)?\(?38\)?{SEP}?\(?0{SEP}?{D}{{2}}\)?(?:{SEP}?{D}){{7}}" + END
)
PHONE_UA_LOCAL = re.compile(START + rf"\(?0{D}{{2}}\)?(?:{SEP}?{D}){{7}}" + END)
PHONE_INTL = re.compile(rf"(?<![\w+])(?:\+|00)[1-9]{D}{{0,2}}(?:{SEP}?\(?{D}+\)?)+" + END)
TAX_ID = re.compile(START + rf"{D}{{10}}" + END)

TAX_WEIGHTS = (-1, 5, 7, 9, 4, 6, 10, 5, 7)


def digits(text: str) -> str:
    return "".join(c for c in text if "0" <= c <= "9")


def iban_ok(value: str) -> bool:
    """ISO 13616: the first 4 characters moved to the end, letters as 10..35, mod 97 is 1."""
    s = value.replace(" ", "").upper()
    moved = s[4:] + s[:4]
    number = "".join(str(int(c, 36)) for c in moved)
    return int(number) % 97 == 1


def luhn_ok(value: str) -> bool:
    total = 0
    for i, c in enumerate(reversed(digits(value))):
        n = int(c)
        if i % 2 == 1:
            n = n * 2 - 9 if n > 4 else n * 2
        total += n
    return total % 10 == 0


def tax_id_ok(value: str) -> bool:
    d = [int(c) for c in value]
    return sum(w * x for w, x in zip(TAX_WEIGHTS, d, strict=False)) % 11 % 10 == d[9]


def intl_phone_ok(value: str) -> bool:
    """8-15 digits after the `+` or `00` (E.164 allows at most 15)."""
    n = digits(value)
    if value.startswith("00"):
        n = n[2:]
    return 8 <= len(n) <= 15


def always(_: str) -> bool:
    return True


@dataclass(frozen=True)
class Rule:
    kind: str  # the mask label: EMAIL, PHONE, TAX_ID, IBAN or CARD
    pattern: re.Pattern
    valid: Callable[[str], bool] = always
    key: Callable[[str], str] = digits  # what counts as the same value


RULES = (
    Rule("IBAN", IBAN, iban_ok, lambda v: v.replace(" ", "").upper()),
    Rule("EMAIL", EMAIL, key=str.casefold),
    Rule("CARD", CARD, luhn_ok),
    Rule("PHONE", PHONE_UA),
    Rule("PHONE", PHONE_UA_LOCAL),
    Rule("PHONE", PHONE_INTL, intl_phone_ok),
    Rule("TAX_ID", TAX_ID, tax_id_ok),
)


@dataclass(frozen=True)
class Masked:
    """The masked text, and how many distinct values of each kind were masked (lower case
    kinds: {"phone": 1, "tax_id": 1}); empty when nothing was found."""

    text: str
    counts: dict[str, int] = field(default_factory=dict)


def mask(text: str) -> Masked:
    """Mask every rule's matches in text (module docstring)."""
    numbers: dict[str, dict[str, int]] = {}

    def replace(rule: Rule) -> Callable[[re.Match], str]:
        def sub(match: re.Match) -> str:
            value = match.group(0)
            if not rule.valid(value):
                return value
            seen = numbers.setdefault(rule.kind, {})
            n = seen.setdefault(rule.key(value), len(seen) + 1)
            return f"[{rule.kind}_{n}]"

        return sub

    for rule in RULES:
        text = rule.pattern.sub(replace(rule), text)
    return Masked(text, {kind.lower(): len(seen) for kind, seen in numbers.items()})
