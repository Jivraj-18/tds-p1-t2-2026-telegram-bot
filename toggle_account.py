#!/usr/bin/env python3
"""Activate one Telegram grading account in .env, comment out the others.

Usage: python3 toggle_account.py <account_number>

Looks for '# --- Account <N> ...' header lines, then comments/uncomments the
TELEGRAM_API_ID / TELEGRAM_API_HASH / TELEGRAM_SESSION_STRING lines that
follow each header, up to the next header or blank-separated block.
"""
import re
import sys

TARGET_KEYS = ("TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_SESSION_STRING")


def main():
    if len(sys.argv) != 2:
        sys.exit("usage: python3 toggle_account.py <account_number>")
    target = sys.argv[1]

    lines = open(".env").read().splitlines()
    out = []
    current_account = None
    header_re = re.compile(r"^#\s*---\s*Account\s+(\d+)\b")

    for line in lines:
        m = header_re.match(line)
        if m:
            current_account = m.group(1)
            out.append(line)
            continue

        stripped = line.lstrip("#").strip()
        is_target_line = any(stripped.startswith(k + "=") for k in TARGET_KEYS)

        if is_target_line and current_account is not None:
            body = stripped
            if current_account == target:
                out.append(body)
            else:
                out.append("#" + body)
        else:
            out.append(line)

    open(".env", "w").write("\n".join(out) + "\n")
    print(f"activated account {target}; all other TELEGRAM_* blocks commented out")


if __name__ == "__main__":
    main()
