#!/usr/bin/env python3
"""
Build all.m3u from CDNLiveTV API with resolved .m3u8 (token) URLs.

Ported from cdnlivetv.ts:
  - decoder regex:   function <name>(s){...atob...}
  - assignment:      var <var>=<decoder>(<id>)+<decoder>(<id>)+...;var _p2pMode
  - vars map:        var <id>='<base64url>'
  - decode:          base64url -> utf8
  - valid only if   ".m3u8" in url
"""

import argparse
import base64
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import unquote

import requests

BASE_URL = "https://api.cdnlivetv.tv/api/v1"
USER = os.environ.get("CDN_USER", "streamsports99")
PLAN = os.environ.get("CDN_PLAN", "vip")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/114.0.0.0 Mobile Safari/537.36"
    ),
    "Referer": "https://streamsports99.su/",
}


# ----------------------------------------------------------------------------
# Core extraction (mirror of cdnlivetv.ts)
# ----------------------------------------------------------------------------
def decode_chunk(value: str) -> str:
    padded = value.replace("-", "+").replace("_", "/")
    padded += "=" * ((4 - len(padded) % 4) % 4)
    try:
        return base64.b64decode(padded).decode("utf-8", errors="replace")
    except Exception:
        return ""


_DECODER_RE = re.compile(r"function (\w+)\(s\)\{[^}]*atob")


def extract_m3u8(html: str) -> str | None:
    """Return the assembled .m3u8 URL from the page HTML, or None."""
    dec_match = _DECODER_RE.search(html)
    if not dec_match:
        return None
    decoder = dec_match.group(1)

    assign_re = re.compile(
        rf"var (\w+)=((?:{re.escape(decoder)}\(\w+\)\+?)+);\s*var _p2pMode"
    )
    assign = assign_re.search(html)
    if not assign:
        return None

    vars_map = {
        m.group(1): m.group(2)
        for m in re.finditer(r"var (\w+)='([A-Za-z0-9+/=_-]+)'", html)
    }

    parts = re.findall(rf"{re.escape(decoder)}\((\w+)\)", assign.group(2))
    url = "".join(decode_chunk(vars_map.get(p, "")) for p in parts)

    return url if ".m3u8" in url else None


def extract_meta(playable_url: str) -> dict:
    """Parse token=... and return {expiresAt: <unix seconds>} if present."""
    token_m = re.search(r"[?&]token=([^&]+)", playable_url)
    if not token_m:
        return {}
    try:
        decoded = base64.b64decode(unquote(token_m.group(1))).decode("utf-8", errors="replace")
        parts = decoded.split(":")
        millis = parts[1] if len(parts) > 1 else ""
        if re.fullmatch(r"\d{13}", millis):
            return {"expiresAt": str(int(millis) // 1000)}
        if re.fullmatch(r"\d{10}", millis):
            return {"expiresAt": millis}
    except Exception:
        pass
    return {}


# ----------------------------------------------------------------------------
# API + resolution
# ----------------------------------------------------------------------------
def fetch_channels(session: requests.Session):
    r = session.get(
        f"{BASE_URL}/channels/",
        params={"user": USER, "plan": PLAN},
        headers=HEADERS,
        timeout=30,
    )
    r.raise_for_status()
    return r.json().get("channels", [])


def resolve_channel(session: requests.Session, ch: dict) -> dict:
    page = (ch.get("url") or "").strip()
    ch["stream_url"] = None
    ch["expires_at"] = None
    if not page:
        return ch
    try:
        r = session.get(page, headers=HEADERS, timeout=30)
        r.raise_for_status()
        url = extract_m3u8(r.text)
        if not url:
            return ch
        meta = extract_meta(url)
        ch["stream_url"] = url
        if "expiresAt" in meta:
            ch["expires_at"] = int(meta["expiresAt"])
    except Exception as e:
        print(f"[warn] {(ch.get('name') or page)}: {e}", file=sys.stderr)
    return ch


def build_m3u(channels, drop_expired: bool = True):
    lines = ["#EXTM3U"]
    count = 0
    now = int(time.time())

    for ch in channels:
        name = (ch.get("name") or "").strip()
        url = ch.get("stream_url") or ""
        image = (ch.get("image") or "").strip()
        status = (ch.get("status") or "").strip()
        expires_at = ch.get("expires_at")

        if not name or not url:
            continue
        if drop_expired and expires_at and expires_at <= now + 30:
            continue

        title = f"[LIVE] {name}" if status == "online" else name
        attrs = [f'tvg-name="{name}"', 'group-title="CHANNELS"']
        if image:
            attrs.append(f'tvg-logo="{image}"')

        lines.append(f"#EXTINF:-1 {' '.join(attrs)},{title}")
        lines.append(url)
        count += 1

    return "\n".join(lines) + "\n", count


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default=os.environ.get("OUTPUT_FILE", "all.m3u"))
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument(
        "--keep-expired", action="store_true",
        help="Include entries whose token is already expired",
    )
    parser.add_argument(
        "--debug", action="store_true",
        help="Print resolved URLs",
    )
    args = parser.parse_args()

    session = requests.Session()

    try:
        channels = fetch_channels(session)
    except Exception as e:
        print(f"ERROR fetching channels: {e}", file=sys.stderr)
        sys.exit(1)

    if not channels:
        print("No channels returned; aborting.", file=sys.stderr)
        sys.exit(1)

    print(f"Resolving {len(channels)} channels with {args.workers} workers...")

    resolved = []
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(resolve_channel, session, ch): ch for ch in channels}
        for i, fut in enumerate(as_completed(futs), 1):
            ch = fut.result()
            resolved.append(ch)
            if args.debug:
                print(f"  {ch.get('name')} -> {ch.get('stream_url')}")
            if i % 25 == 0:
                print(f"  ... {i}/{len(channels)}")

    content, count = build_m3u(resolved, drop_expired=not args.keep_expired)
    with open(args.output, "w", encoding="utf-8") as f:
        f.write(content)

    ok = sum(1 for c in resolved if c.get("stream_url"))
    expired = sum(
        1 for c in resolved
        if c.get("expires_at") and c["expires_at"] <= int(time.time())
    )
    print(
        f"Wrote {args.output}: {count} playable, "
        f"{ok} resolved, {expired} expired, {len(channels) - ok} unresolved"
    )


if __name__ == "__main__":
    main()
