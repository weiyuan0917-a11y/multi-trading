"""One-time local OAuth connection for the Community quote provider."""
from __future__ import annotations

import os
import sys
import webbrowser


def main() -> int:
    client_id = os.getenv("LONGBRIDGE_OAUTH_CLIENT_ID", "").strip()
    if not client_id:
        print("Set LONGBRIDGE_OAUTH_CLIENT_ID before connecting.", file=sys.stderr)
        return 2
    try:
        from longbridge.openapi import Config, OAuthBuilder
    except ImportError:
        print("Install requirements.txt before connecting.", file=sys.stderr)
        return 2

    def open_authorization(url: str) -> None:
        print("Opening Longbridge OAuth authorization in your browser.")
        print(url)
        webbrowser.open_new_tab(url)

    oauth = OAuthBuilder(client_id).build(open_authorization)
    # Building the configuration validates the completed flow and lets the SDK
    # keep its OAuth token in its user-profile token store, not in this repo.
    Config.from_oauth(oauth)
    print("Longbridge OAuth connection is ready for read-only Community quotes.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
