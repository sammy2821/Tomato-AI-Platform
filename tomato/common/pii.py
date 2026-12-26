"""PII redaction for text and JSON-like structures.

Redaction is one-way: the provider sees [PHONE], and the original is never kept. Distinct values in
one request get distinct labels ([PHONE], [PHONE_2]) so the model can still tell two numbers apart.

Covers email, phone, Aadhaar, PAN and payment cards, in ASCII and Devanagari digits, plus Hindi text:
numbers spoken as words ("नौ आठ सात…", "nau aath saat…"), spelled-out emails ("राहुल एट जीमेल डॉट कॉम"),
and self-introduced names and addresses ("मेरा नाम … है").
"""

import json
import logging
import re

_DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")  # 1:1, so offsets are preserved

_EMAIL = re.compile(r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")
_CARD = re.compile(r"(?<!\d)\d{4}([ \-]?)\d{4}\1\d{4}\1\d{4}(?!\d)")
_PAN = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{5}[ \-]?\d{4}[ \-]?[A-Za-z](?![A-Za-z0-9])")
_AADHAAR = re.compile(r"(?<![\d+])(?<!\d[ \-])\d{4}([ \-]?)\d{4}\1\d{4}(?![ \-]?\d)")
_CC = r"(?:\(?\+?\s?91\)?[ .\-]*|0)?"
_PHONE = re.compile(
    r"(?<![\w.])(?:"
    + _CC
    + r"[6-9](?:\d{9}|\d{4}[ .\-]\d{5}|\d{3}[ .\-]\d{6}|\d{3}[ .\-]\d{3}[ .\-]\d{3}|\d{2}[ .\-]\d{3}[ .\-]\d{4}|\d(?:[ .\-]\d{2}){4})"
    r"|\(?\d{3}\)?[ .\-]\d{3}[ .\-]\d{4}"  # 555-123-4567
    r"|\+\d{1,3}(?:[ .\-]?\(?\d{2,5}\)?){2,4}"  # other international formats
    r"|0\d{2,4}[ \-]\d{3,4}[ \-]?\d{3,4}"  # landline with STD code
    r")(?!\d)"
)

_DIGIT_WORDS = (
    "शून्य|जीरो|ज़ीरो|एक|दो|तीन|चार|पांच|पाँच|पाच|छह|छः|छे|छ|सात|आठ|नौ|"
    "shunya|zero|oh|ek|do|teen|tin|char|chaar|paanch|panch|chhah|chhe|cheh|che|saat|sat|aath|aat|nau|"
    "one|two|three|four|five|six|seven|eight|nine"
)
_REPEAT = r"(?:(?:double|triple|डबल|ट्रिपल)[\s,\-]+)?"
_W = r"[\w\u0900-\u097F]"  # \w alone misses Devanagari vowel signs
_SPOKEN_PHONE = re.compile(
    rf"(?<!{_W}){_REPEAT}(?:{_DIGIT_WORDS}|\d)(?:[\s,\-।]+{_REPEAT}(?:{_DIGIT_WORDS}|\d)){{7,13}}(?!{_W})", re.I
)
_SPOKEN_EMAIL = re.compile(
    rf"(?<![\w\u0900-\u097F.]){_W}[\w\u0900-\u097F.]*\s+(?:at\s+the\s+rate(?:\s+of)?|at|एट\s+द\s+रेट|ऐट\s+द\s+रेट|एट|ऐट)\s+"
    rf"(?:gmail|yahoo|outlook|hotmail|rediffmail|जीमेल|याहू|आउटलुक|हॉटमेल|रेडिफमेल|{_W}+)"
    r"\s*(?:\.|dot|डॉट|डाट)\s*(?:com|in|org|net|co|कॉम|इन|ऑर्ग|नेट)"
    rf"(?!{_W})",
    re.I,
)
_HINDI_NAME = re.compile(
    rf"((?:मेरा|हमारा)\s+(?:पूरा\s+)?नाम\s+|mera\s+(?:poora\s+)?naam\s+)({_W}+(?:\s+{_W}+){{0,2}}?)(\s+(?:है|हैं|hai|h)(?!{_W}))", re.I
)
_HINDI_ADDRESS = re.compile(
    r"((?:मेरा|हमारा|घर\s+का)\s+(?:पता|एड्रेस)\s+|mera\s+(?:pata|address)\s+)([^।\n]{4,120}?)(\s+(?:है|हैं|hai)(?=[\s।,.!?]|$))", re.I
)


class Redactor:
    """One instance per request, so labels are consistent across all its messages."""

    def __init__(self):
        self.counts: dict[str, int] = {}
        self._labels: dict[tuple[str, str], str] = {}
        self._distinct: dict[str, int] = {}

    def _label(self, kind: str, value: str) -> str:
        self.counts[kind] = self.counts.get(kind, 0) + 1
        norm = re.sub(r"[\W_]+", "", value).lower()
        if kind == "phone":
            norm = norm[-10:]
        if (kind, norm) not in self._labels:
            n = self._distinct[kind] = self._distinct.get(kind, 0) + 1
            self._labels[kind, norm] = f"[{kind.upper()}]" if n == 1 else f"[{kind.upper()}_{n}]"
        return self._labels[kind, norm]

    def _sub(self, pattern: re.Pattern, kind: str, text: str) -> str:
        """Match on ASCII-normalised digits, splice into the original text."""
        out, last = [], 0
        for m in pattern.finditer(text.translate(_DEVANAGARI_DIGITS)):
            out += [text[last : m.start()], self._label(kind, m.group())]
            last = m.end()
        return "".join(out) + text[last:] if out else text

    def text(self, s: str) -> str:
        if not s:
            return s
        if "@" in s:
            s = self._sub(_EMAIL, "email", s)
        if any(c.isdigit() for c in s):
            s = self._sub(_CARD, "card", s)
            s = self._sub(_PAN, "pan", s)
            s = self._sub(_PHONE, "phone", s)
            s = self._sub(_AADHAAR, "aadhaar", s)
        s = self._sub(_SPOKEN_PHONE, "phone", s)
        s = self._sub(_SPOKEN_EMAIL, "email", s)
        for pat, kind in ((_HINDI_NAME, "name"), (_HINDI_ADDRESS, "address")):
            s = pat.sub(lambda m, k=kind: m[1] + self._label(k, m[2]) + m[3], s)
        return s

    def value(self, v):
        """Walk any JSON value. A number that is PII becomes a string label, so JSON stays valid."""
        if isinstance(v, str):
            return self.json_text(v)
        if isinstance(v, bool) or v is None:
            return v
        if isinstance(v, int):
            s = self.text(str(v))
            return s if s != str(v) else v
        if isinstance(v, list):
            return [self.value(x) for x in v]
        if isinstance(v, dict):
            return {k: self.value(x) for k, x in v.items()}
        return v

    def json_text(self, s: str) -> str:
        """Redact a string that may itself be JSON (tool arguments, tool results) without breaking it."""
        if s[:1] in "{[" and s[-1:] in "}]":
            try:
                parsed = json.loads(s)
            except ValueError:
                return self.text(s)
            clean = self.value(parsed)
            return s if clean == parsed else json.dumps(clean, ensure_ascii=False)
        return self.text(s)

    def messages(self, messages: list[dict]) -> list[dict]:
        out = []
        for m in messages:
            m = dict(m)
            c = m.get("content")
            if isinstance(c, str):
                m["content"] = self.json_text(c)
            elif isinstance(c, list):
                m["content"] = [
                    {**p, "text": self.text(p["text"])} if isinstance(p, dict) and isinstance(p.get("text"), str) else p
                    for p in c
                ]
            if isinstance(m.get("name"), str):
                m["name"] = self.text(m["name"])
            if m.get("tool_calls"):
                m["tool_calls"] = [self._tool_call(t) for t in m["tool_calls"]]
            out.append(m)
        return out

    def _tool_call(self, t: dict) -> dict:
        fn = t.get("function") or {}
        if isinstance(fn.get("arguments"), str):
            t = {**t, "function": {**fn, "arguments": self.json_text(fn["arguments"])}}
        return t


def redact(s: str) -> str:
    return Redactor().text(s)


class RedactingFilter(logging.Filter):
    """Last line of defence: every process log line is redacted, whoever wrote it."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg, record.args = redact(record.getMessage()), None
        return True


def setup_logging():
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    handler.addFilter(RedactingFilter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    logging.getLogger("httpx").setLevel(logging.WARNING)
