"""Shared, offline Gmail validation for the Mac preparer and US2 preflight."""

import json
import re
from pathlib import Path
from string import Template

TEMPLATE = Path(__file__).resolve().with_name("alertmanager.yml.tmpl")
ADDRESS = re.compile(
    r"[a-zA-Z0-9_+-]+(?:[.][a-zA-Z0-9_+-]+)*@"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?[.])+[A-Za-z]{2,63}"
)


def check_password(code):
    if not re.fullmatch(r"[a-zA-Z0-9]{16}", code):
        raise ValueError("invalid Gmail application password format")


def render(sender, recipient):
    # Only validated mailboxes are substituted. This function never receives a password.
    if not re.fullmatch(r"[a-z0-9]+(?:[.][a-z0-9]+)*@gmail[.]com", sender):
        raise ValueError("expected a personal Gmail sender")
    for address in (sender, recipient):
        if (
            len(address) > 254
            or len(address.split("@")[0]) > 64
            or not ADDRESS.fullmatch(address)
        ):
            raise ValueError("expected a single mailbox")
    template = Template(TEMPLATE.read_text(encoding="ascii"))
    return template.substitute(
        sender=json.dumps(sender), recipient=json.dumps(recipient)
    ).encode("ascii")


def production_config(sender, recipient):
    config = render(sender, recipient)
    if (
        sender == "offline.sender@gmail.com"
        or re.search(
            r"(?i)(?:[.@](?:test|invalid|local|example)|[.@]example[.](?:org|com|net))$",
            recipient,
        )
        or re.search(
            r"(?i)(?:^|[.@_-])(?:mock|p2a|sub2api-2a|discard)(?:$|[.@_-])", recipient
        )
    ):
        raise ValueError("test mailbox")
    return config
