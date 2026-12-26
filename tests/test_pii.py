import json

import pytest

from tomato.common.pii import Redactor, redact


@pytest.mark.parametrize(
    "s",
    [
        "9876543210", "98765 43210", "+91 98765 43210", "+91-9876543210", "919876543210", "09876543210",
        "(+91) 98765-43210", "987-654-3210", "9876 543 210", "98 76 54 32 10", "+1 415 555 2671", "555-123-4567",
        "०९८७६५४३२१०", "९८७६५४३२१०", "022-2345 6789",
        "नौ आठ सात छह पांच चार तीन दो एक शून्य", "nau aath saat chhe paanch char teen do ek shunya",
        "nine eight seven six five four three two one zero",
    ],
)  # fmt: skip
def test_phone(s):
    assert redact(f"call me on {s} please") == "call me on [PHONE] please"


@pytest.mark.parametrize("s", ["a.b+c@example.co.in", "rahul at the rate gmail dot com", "राहुल एट जीमेल डॉट कॉम"])
def test_email(s):
    assert redact(f"mail: {s} now") == "mail: [EMAIL] now"


@pytest.mark.parametrize("s", ["1234 5678 9012", "2345-6789-0123", "234567890123", "२३४५ ६७८९ ०१२३"])
def test_aadhaar(s):
    assert redact(f"aadhaar {s}.") == "aadhaar [AADHAAR]."


@pytest.mark.parametrize("s", ["ABCDE1234F", "abcde1234f", "ABCDE 1234 F"])
def test_pan(s):
    assert redact(f"PAN is {s}, ok") == "PAN is [PAN], ok"


@pytest.mark.parametrize(
    "s",
    [
        "order TOM-1001 cost ₹650 on 2026-12-26", "99 2024-12-26", "epoch 1766712345678", "order #12345678",
        "ship 100 200 300 units", "do you want one or two pizzas?", "pincode 560001", "v1.2.3.4 build 20261226",
        "3.14159265358979",
    ],
)  # fmt: skip
def test_leaves_ordinary_numbers_alone(s):
    assert redact(s) == s


def test_hindi_name_and_address():
    assert redact("मेरा नाम राहुल शर्मा है और मेरा पता 12 एमजी रोड पुणे है।") == "मेरा नाम [NAME] है और मेरा पता [ADDRESS] है।"
    assert redact("mera naam Rahul hai") == "mera naam [NAME] hai"


def test_same_value_same_label_across_messages():
    r = Redactor()
    out = r.messages([{"role": "user", "content": "9876543210 or 9123456789"}, {"role": "user", "content": "+91 98765 43210"}])
    assert [m["content"] for m in out] == ["[PHONE] or [PHONE_2]", "[PHONE]"]
    assert r.counts == {"phone": 3}


def test_tool_arguments_stay_valid_json():
    r = Redactor()
    m = r.messages([{"role": "assistant", "content": None, "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "f", "arguments": '{"phone": 9876543210, "n": 3}'}}]}])  # fmt: skip
    assert json.loads(m[0]["tool_calls"][0]["function"]["arguments"]) == {"phone": "[PHONE]", "n": 3}
