"""Host configuration probe for the one switch this plugin needs.

Background delivery only works when the host may inject a message back into the
session. That is a single flag under ``plugins.entries``; everything else stays
Hermes' business, so this module never reads another key.
"""

from __future__ import annotations


def injection_enabled() -> bool:
    """True only when ``allow_gateway_injection`` is literally the boolean True."""
    try:
        from hermes_cli.config import load_config

        config = load_config()
        entry = (
            (config or {})
            .get("plugins", {})
            .get("entries", {})
            .get("hermes-dsh-delegation", {})
        )
        return entry.get("allow_gateway_injection") is True
    except Exception:  # noqa: BLE001 - no host config (tests, ad-hoc probes) means off
        return False
