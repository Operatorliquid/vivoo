"""The browser only loads what the gateway's content policy allows."""
from pathlib import Path

CADDYFILE = Path(__file__).resolve().parents[3] / "infra" / "deploy" / "Caddyfile"


def _policy() -> dict[str, str]:
    line = next(line for line in CADDYFILE.read_text(encoding="utf-8").splitlines() if "Content-Security-Policy" in line)
    directives = line.split('"')[1].split(";")
    return {part.split()[0]: part for part in (item.strip() for item in directives) if part}


def test_videos_and_their_still_pictures_may_come_from_the_media_bucket() -> None:
    policy = _policy()
    # Videos play from the bucket, and so do the small pictures shown in the
    # library: without the bucket in img-src every card stays dark.
    assert "{$S3_MEDIA_ORIGIN}" in policy["media-src"]
    assert "{$S3_MEDIA_ORIGIN}" in policy["img-src"]
    assert policy["default-src"] == "default-src 'self'"
