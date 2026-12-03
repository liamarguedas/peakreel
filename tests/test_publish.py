from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Literal

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from peakreel.config import ChannelConfig, Config, Handles, Platform, PublishConfig, load_config
from peakreel.db import connect, ensure_channel, init_db, insert_clip
from peakreel.publish.metadata import (
    ClipFacts,
    PostMetadata,
    build_metadata,
    game_hashtag,
    measure,
    validate,
)
from peakreel.publish.publishers import (
    ClipPackage,
    ExportPublisher,
    PublishError,
    PublishMode,
    PublishResult,
)
from peakreel.publish.queue import Edit, cancel_clip, clip_route, process_due, queue_clip
from peakreel.review.app import create_app
from peakreel.review.store import block_channels, get_clip, update_clip, view_of
from tests.conftest import MemoryKeyring, WriteConfig

T0 = 1_794_900_000.0
CREDIT = "Clip from twitch.tv/alpha"


# The pre-2026-11-19 default caption, with the credit line and mention.
CREDITED: dict[Literal["title", "text"], str] = {
    "title": "{title}",
    "text": "{title}\n\n{description}\n\n{credit} {mention}\n\n{hashtags}",
}


def facts(**kwargs: Any) -> ClipFacts:
    channel = kwargs.pop("channel", None) or ChannelConfig(
        name="alpha", display_name="Alpha", handles=Handles(tiktok="alpha_tt", youtube="alphayt")
    )
    return ClipFacts(channel=channel, title=kwargs.pop("title", "No way"), **kwargs)


# -- metadata ---------------------------------------------------------------------------------


def test_measure_units() -> None:
    text = "gg 🎉 é"
    assert measure(text, "chars") == 6
    assert measure(text, "utf16") == 7  # the emoji is a surrogate pair
    assert measure(text, "bytes") == 10


def test_game_hashtag() -> None:
    assert game_hashtag("Grand Theft Auto VI") == "GrandTheftAutoVI"
    assert game_hashtag("ファイナルファンタジー XIV") == "ファイナルファンタジーXIV"
    assert game_hashtag("!!!") is None


def test_default_captions_name_the_streamer_only_as_a_hashtag() -> None:
    # The name is on the video (the name band); in the caption only as the hashtag
    # people search for, never in the words.
    settings = PublishConfig()
    for platform in ("youtube", "tiktok", "instagram", "facebook"):
        meta = build_metadata(facts(game="Grand Theft Auto VI"), platform, settings)
        assert "#Alpha" in meta.text and "twitch.tv" not in meta.text
        assert "alpha" not in meta.text.lower().replace("#alpha", "")
        assert "@" not in meta.text and meta.credit == ""
        assert validate(meta, settings.limits(platform)) == []
        assert "#GrandTheftAutoVI" in meta.text
    youtube = build_metadata(facts(), "youtube", settings)
    assert youtube.title == "No way"
    assert youtube.tags[:2] == ("Alpha", "twitch")  # "alpha" is a duplicate of "Alpha"


def test_a_template_with_credit_and_mentions_uses_only_known_handles() -> None:
    settings = PublishConfig()
    youtube = build_metadata(facts(), "youtube", settings, CREDITED)
    assert CREDIT in youtube.text and "@alphayt" in youtube.text
    assert "@alpha_tt" in build_metadata(facts(), "tiktok", settings, CREDITED).text
    no_handle = build_metadata(facts(), "instagram", settings, CREDITED).text
    assert "@" not in no_handle  # no handle: no guess


def test_instagram_keeps_five_hashtags() -> None:
    channel = ChannelConfig(name="alpha", hashtags=("a1", "a2", "a3", "a4"))
    meta = build_metadata(facts(channel=channel, game="Some Game"), "instagram", PublishConfig())
    assert meta.hashtags == ("Alpha", "a1", "a2", "a3", "a4")  # the streamer's name first
    assert "kept the first 5 of 8 hashtags" in meta.notes
    plain = PublishConfig(streamer_hashtag=False)
    assert build_metadata(facts(channel=channel), "instagram", plain).hashtags[0] == "a1"
    assert validate(meta, PublishConfig().instagram) == []


def test_shortening_order_description_then_hashtags_then_title() -> None:
    settings = PublishConfig.model_validate({"tiktok": {"text_max": 120, "text_unit": "utf16"}})
    long_description = " ".join(["word"] * 60)
    meta = build_metadata(facts(description=long_description), "tiktok", settings, CREDITED)
    assert measure(meta.text, "utf16") <= 120
    assert CREDIT in meta.text
    assert "description shortened" in meta.notes
    assert meta.hashtags == ("Alpha", "twitch", "clips")  # description went first

    tight = PublishConfig.model_validate({"tiktok": {"text_max": 60, "text_unit": "utf16"}})
    meta = build_metadata(facts(title="A fairly long title here"), "tiktok", tight, CREDITED)
    assert measure(meta.text, "utf16") <= 60
    assert CREDIT in meta.text
    assert any("hashtag" in note for note in meta.notes)


def test_utf16_counting_with_emoji() -> None:
    settings = PublishConfig.model_validate({"tiktok": {"text_max": 80, "text_unit": "utf16"}})
    meta = build_metadata(facts(description="🎉" * 30), "tiktok", settings)
    assert measure(meta.text, "utf16") <= 80
    assert len(meta.text) < measure(meta.text, "utf16")  # emoji counted double


def test_credit_is_never_dropped_to_fit() -> None:
    settings = PublishConfig.model_validate({"tiktok": {"text_max": 20, "text_unit": "utf16"}})
    meta = build_metadata(facts(), "tiktok", settings, CREDITED)
    assert CREDIT in meta.text
    assert any("limit 20" in p for p in validate(meta, settings.tiktok))


def test_youtube_title_limit_and_forbidden_characters() -> None:
    meta = build_metadata(facts(title="<b>" + "x" * 150), "youtube", PublishConfig())
    assert meta.title is not None
    assert len(meta.title) <= 100
    assert meta.title.endswith("...")
    assert "<" not in meta.title
    assert validate(meta, PublishConfig().youtube) == []


def test_youtube_tags_fit_500_characters() -> None:
    channel = ChannelConfig(name="alpha", hashtags=tuple(f"tag{i:03d}longword" for i in range(60)))
    meta = build_metadata(facts(channel=channel), "youtube", PublishConfig())
    assert sum(len(t) for t in meta.tags) + len(meta.tags) - 1 <= 500


def test_build_is_deterministic() -> None:
    first = build_metadata(facts(description="x " * 3000), "youtube", PublishConfig())
    second = build_metadata(facts(description="x " * 3000), "youtube", PublishConfig())
    assert first == second
    assert measure(first.text, "bytes") <= 5000


def test_validate_catches_reviewer_edits() -> None:
    limits = PublishConfig().instagram
    meta = build_metadata(facts(), "instagram", PublishConfig(), CREDITED)
    no_credit = PostMetadata.from_json({**meta.to_json(), "text": "lol #a"})
    assert any("credit line is missing" in p for p in validate(no_credit, limits))
    tags = " ".join(f"#t{i}" for i in range(6))
    too_many = PostMetadata.from_json({**meta.to_json(), "text": f"{CREDIT} {tags}"})
    assert "6 hashtags, limit 5" in validate(too_many, limits)


def test_partial_platform_override_keeps_platform_defaults() -> None:
    settings = PublishConfig.model_validate({"tiktok": {"daily_cap": 3}})
    assert (settings.tiktok.daily_cap, settings.tiktok.text_unit) == (3, "utf16")
    assert settings.youtube.title_max == 100


def test_template_and_channel_validation(write_config: WriteConfig) -> None:
    with pytest.raises(ValidationError, match="unknown variables"):
        PublishConfig(templates={"tiktok": {"text": "{title} {credit} {oops}"}})
    with pytest.raises(ValidationError, match="must contain"):
        PublishConfig(templates={"tiktok": {"text": "{title}"}})
    with pytest.raises(ValidationError, match="not a valid handle"):
        ChannelConfig(name="alpha", handles=Handles(tiktok="bad handle"))
    with pytest.raises(ValidationError, match="hashtags may contain"):
        ChannelConfig(name="alpha", hashtags=("no spaces",))
    custom = PublishConfig(templates={"tiktok": {"text": "{streamer} - {title}\n{credit}"}})
    meta = build_metadata(facts(), "tiktok", custom, custom.templates["tiktok"])
    assert meta.text == f"Alpha - No way\n{CREDIT}"


# -- queue ------------------------------------------------------------------------------------


@pytest.fixture
def setup(write_config: WriteConfig) -> tuple[Config, sqlite3.Connection, int]:
    path = write_config(
        {
            "channels": [
                {"name": "alpha", "display_name": "Alpha", "handles": {"tiktok": "alpha_tt"},
                 "permission": "unknown"},
            ],
            "publish": {"tiktok": {"min_spacing_min": 60, "daily_cap": 2}},
        }
    )  # fmt: skip
    config = load_config(path)
    init_db(config.db_path)
    conn = connect(config.db_path)
    clip_id = add_clip(config, conn, "c1", T0)
    return config, conn, clip_id


def add_clip(config: Config, conn: sqlite3.Connection, name: str, start: float) -> int:
    clip_dir = config.outbox_dir / "alpha"
    clip_dir.mkdir(parents=True, exist_ok=True)
    (clip_dir / f"{name}.mp4").write_bytes(b"h")
    (clip_dir / f"{name}.vertical.mp4").write_bytes(b"v")
    (clip_dir / f"{name}.json").write_text(
        json.dumps({"stream": {"game": "Grand Theft Auto VI"}}), encoding="utf-8"
    )
    clip_id = insert_clip(
        conn, channel_id=ensure_channel(conn, "alpha"), spike_id=None, start_ts=start,
        end_ts=start + 30, path=clip_dir / f"{name}.mp4", sidecar_path=clip_dir / f"{name}.json",
    )  # fmt: skip
    conn.execute(
        "UPDATE clips SET vertical_path = ?, title = 'Huge play', flags = '[]' WHERE id = ?",
        (str(clip_dir / f"{name}.vertical.mp4"), clip_id),
    )
    conn.commit()
    return clip_id


def pubs(conn: sqlite3.Connection, clip_id: int) -> dict[str, sqlite3.Row]:
    rows = conn.execute("SELECT * FROM publications WHERE clip_id = ?", (clip_id,)).fetchall()
    return {r["platform"]: r for r in rows}


def test_approving_exports_a_package_per_platform(
    setup: tuple[Config, sqlite3.Connection, int],
) -> None:
    config, conn, clip_id = setup
    view = update_clip(config, conn, clip_id, state="approved")
    rows = pubs(conn, clip_id)
    assert {p: r["state"] for p, r in rows.items()} == dict.fromkeys(
        ("youtube", "tiktok", "instagram", "facebook"), "exported"
    )
    assert {p["platform"] for p in view.publications} == {
        "youtube",
        "tiktok",
        "instagram",
        "facebook",
    }
    tiktok = Path(rows["tiktok"]["url"])
    assert tiktok.parent.parent == config.publish_dir / "main" / "tiktok"
    assert sorted(p.name for p in tiktok.iterdir()) == [
        "checklist.md", "description.txt", "metadata.json", "video.mp4",
    ]  # fmt: skip
    caption = (tiktok / "description.txt").read_text(encoding="utf-8")
    assert caption.startswith("Huge play")
    assert "alpha" not in caption.lower().replace("#alpha", "")  # in words: video only
    assert "#Alpha" in caption
    assert "#GrandTheftAutoVI" in caption
    assert (tiktok / "video.mp4").read_bytes() == b"v"
    assert "UNKNOWN" in (tiktok / "checklist.md").read_text(encoding="utf-8")
    youtube = Path(rows["youtube"]["url"])
    assert (youtube / "title.txt").read_text(encoding="utf-8") == "Huge play\n"
    assert (youtube / "tags.txt").exists()

    # Approving again re-exports in place: still one row and one package per platform.
    update_clip(config, conn, clip_id, state="approved", title="Even better")
    assert len(conn.execute("SELECT * FROM publications").fetchall()) == 4
    assert (tiktok / "description.txt").read_text(encoding="utf-8").startswith("Even better")
    assert len(list((config.publish_dir / "main" / "tiktok").glob("*/*"))) == 1


def test_platform_choice_edits_and_rejected_edits(
    setup: tuple[Config, sqlite3.Connection, int],
) -> None:
    config, conn, clip_id = setup
    from peakreel.review.store import ReviewError

    six = " ".join(f"#t{i}" for i in range(6))
    with pytest.raises(ReviewError, match="hashtags, limit"):
        update_clip(config, conn, clip_id, state="approved", posts={"instagram": Edit(text=six)})
    assert pubs(conn, clip_id) == {}  # nothing queued
    assert get_clip(conn, clip_id)["state"] == "new"  # type: ignore[index]

    edited = f"My caption\n\n{CREDIT}\n\n#gg"
    update_clip(config, conn, clip_id, state="approved", platforms=["tiktok"],
                posts={"tiktok": Edit(text=edited)})  # fmt: skip
    rows = pubs(conn, clip_id)
    assert set(rows) == {"tiktok"}
    caption = Path(rows["tiktok"]["url"]) / "description.txt"
    assert caption.read_text(encoding="utf-8") == edited + "\n"
    # A later re-export keeps the reviewer's edit even when the title changes.
    update_clip(config, conn, clip_id, state="approved", title="New", platforms=["tiktok"])
    assert caption.read_text(encoding="utf-8") == edited + "\n"


def test_unapprove_and_takedown_cancel_packages(
    setup: tuple[Config, sqlite3.Connection, int],
) -> None:
    config, conn, clip_id = setup
    update_clip(config, conn, clip_id, state="approved")
    packages = [Path(r["url"]) for r in pubs(conn, clip_id).values()]
    assert all(p.is_dir() for p in packages)
    update_clip(config, conn, clip_id, state="rejected")
    assert not any(p.exists() for p in packages)
    assert {r["state"] for r in pubs(conn, clip_id).values()} == {"cancelled"}

    update_clip(config, conn, clip_id, state="approved")
    assert all(p.is_dir() for p in packages)
    block_channels(config, conn, ["alpha"])
    assert not any(p.exists() for p in packages)
    assert {r["state"] for r in pubs(conn, clip_id).values()} == {"cancelled"}


class FlakyNetwork:
    """A network-style publisher: fails, then succeeds; remembers every upload."""

    modes: frozenset[PublishMode] = frozenset({"private", "public"})

    def __init__(self, platform: Platform, failures: int = 0) -> None:
        self.platform: Platform = platform
        self.failures = failures
        self.uploads: list[int] = []
        self.known: dict[int, PublishResult] = {}

    def validate(self, clip: ClipPackage, meta: PostMetadata) -> list[str]:
        return []

    def publish(self, clip: ClipPackage, meta: PostMetadata, mode: PublishMode) -> PublishResult:
        if self.failures:
            self.failures -= 1
            raise PublishError("HTTP 503")
        self.uploads.append(clip.clip_id)
        result = PublishResult("published", remote_id=f"v{clip.clip_id}", url="https://x/v")
        self.known[clip.clip_id] = result
        return result

    def poll_status(self, clip: ClipPackage, remote_id: str | None) -> PublishResult | None:
        return self.known.get(clip.clip_id)

    def remove(self, clip: ClipPackage, url: str | None) -> bool:
        return False


def network_config(config: Config, mode: str = "private") -> Config:
    publish = config.publish.model_copy(
        update={"mode": mode, "platforms": ("youtube",), "max_attempts": 3, "retry_initial_s": 10}
    )
    return config.model_copy(update={"publish": publish})


def test_retries_with_backoff_then_fails(setup: tuple[Config, sqlite3.Connection, int]) -> None:
    config, conn, clip_id = setup
    config = network_config(config)
    row = get_clip(conn, clip_id)
    assert row is not None
    queue_clip(config, conn, view_of(row), row, ["youtube"], now=T0)
    flaky = FlakyNetwork("youtube", failures=5)
    publishers = {"youtube": flaky}
    process_due(config, conn, publishers, now=T0)  # type: ignore[arg-type]
    pub = pubs(conn, clip_id)["youtube"]
    assert (pub["state"], pub["attempts"], pub["next_attempt_at"]) == ("approved", 1, T0 + 10)
    assert process_due(config, conn, publishers, now=T0 + 5) == []  # type: ignore[arg-type]
    process_due(config, conn, publishers, now=T0 + 10)  # type: ignore[arg-type]
    assert pubs(conn, clip_id)["youtube"]["next_attempt_at"] == T0 + 10 + 20  # doubled
    process_due(config, conn, publishers, now=T0 + 30)  # type: ignore[arg-type]
    pub = pubs(conn, clip_id)["youtube"]
    assert (pub["state"], pub["attempts"], pub["error"]) == ("failed", 3, "HTTP 503")


def test_crash_mid_upload_never_posts_twice(
    setup: tuple[Config, sqlite3.Connection, int],
) -> None:
    config, conn, clip_id = setup
    config = network_config(config)
    other = add_clip(config, conn, "c2", T0 + 1)
    for cid in (clip_id, other):
        row = get_clip(conn, cid)
        assert row is not None
        queue_clip(config, conn, view_of(row), row, ["youtube"], now=T0)
    network = FlakyNetwork("youtube")
    # Simulate a kill after the upload of clip 1 went through but before the result was
    # recorded, and a kill before clip 2's upload started: both rows are 'uploading'.
    network.known[clip_id] = PublishResult("published", remote_id="v1", url="https://x/v1")
    conn.execute("UPDATE publications SET state = 'uploading', attempts = 1")
    conn.commit()

    results = process_due(config, conn, {"youtube": network}, now=T0 + 99999)  # type: ignore[arg-type]
    assert network.uploads == []  # nothing sent again
    assert {r.clip_id: r.state for r in results} == {clip_id: "published", other: "failed"}
    assert "check the platform" in pubs(conn, other)["youtube"]["error"]
    # A published clip is never re-queued.
    row = get_clip(conn, clip_id)
    assert row is not None
    notes = queue_clip(config, conn, view_of(row), row, ["youtube"], now=T0 + 99999)
    assert notes == ["youtube: already published, left as is"]
    assert process_due(config, conn, {"youtube": network}, now=T0 + 99999) == []  # type: ignore[arg-type]
    # Cancelling cannot remove a published post: it is reported instead.
    assert cancel_clip(config, conn, view_of(row), row) == ["main/youtube: published https://x/v1"]


def test_interrupted_export_is_written_again(
    setup: tuple[Config, sqlite3.Connection, int],
) -> None:
    config, conn, clip_id = setup
    row = get_clip(conn, clip_id)
    assert row is not None
    queue_clip(config, conn, view_of(row), row, ["tiktok"], now=T0)
    conn.execute("UPDATE publications SET state = 'uploading'")
    conn.commit()
    (result,) = process_due(config, conn, now=T0)
    assert result.state == "exported"
    assert Path(pubs(conn, clip_id)["tiktok"]["url"]).is_dir()


def test_dry_run_changes_nothing(setup: tuple[Config, sqlite3.Connection, int]) -> None:
    config, conn, clip_id = setup
    row = get_clip(conn, clip_id)
    assert row is not None
    queue_clip(config, conn, view_of(row), row, ["tiktok"], now=T0)
    (result,) = process_due(config, conn, now=T0, dry_run=True)
    assert (result.state, result.detail) == ("approved", "would export")
    assert pubs(conn, clip_id)["tiktok"]["state"] == "approved"
    assert not config.publish_dir.exists()


def test_export_publisher_refuses_other_modes(tmp_path: Path) -> None:
    clip = ClipPackage(1, "c1", tmp_path / "missing.mp4", None, ChannelConfig(name="a"), None, [])
    publisher = ExportPublisher("tiktok", tmp_path)
    meta = build_metadata(facts(), "tiktok", PublishConfig())
    with pytest.raises(PublishError, match="only export"):
        publisher.publish(clip, meta, "public")
    with pytest.raises(PublishError, match="video file missing"):
        publisher.publish(clip, meta, "export")


# -- review API -------------------------------------------------------------------------------


def test_review_api_posts_preview_and_approve(
    setup: tuple[Config, sqlite3.Connection, int],
) -> None:
    config, conn, clip_id = setup
    conn.close()
    client = TestClient(create_app(config), base_url="http://127.0.0.1")
    settings = client.get("/api/settings").json()
    assert settings["mode"] == "export"
    assert settings["enabled"] == ["youtube", "tiktok", "instagram", "facebook"]
    routed = client.get(f"/api/clips/{clip_id}/posts").json()
    assert routed["route"]["account"]["id"] == "main"
    preview = routed["posts"]
    assert set(preview) == {"youtube", "tiktok", "instagram", "facebook"}
    assert preview["tiktok"]["problems"] == []
    assert preview["tiktok"]["limits"] == {
        "title_max": None,
        "text_max": 2200,
        "text_unit": "utf16",
    }
    assert preview["youtube"]["meta"]["title"] == "Huge play"
    assert preview["tiktok"]["publication"] is None

    six = " ".join(f"#t{i}" for i in range(6))
    bad = client.post(
        f"/api/clips/{clip_id}", json={"state": "approved", "posts": {"instagram": {"text": six}}}
    )
    assert bad.status_code == 409
    assert "hashtags, limit 5" in bad.json()["detail"]
    assert (
        client.post(
            f"/api/clips/{clip_id}", json={"state": "approved", "platforms": ["myspace"]}
        ).status_code
        == 422
    )

    ok = client.post(f"/api/clips/{clip_id}", json={"state": "approved", "platforms": ["tiktok"]})
    assert ok.status_code == 200
    assert [p["platform"] for p in ok.json()["publications"]] == ["tiktok"]
    assert ok.json()["publications"][0]["state"] == "exported"
    after = client.get(f"/api/clips/{clip_id}/posts").json()["posts"]
    assert after["tiktok"]["publication"]["state"] == "exported"


# -- accounts per language --------------------------------------------------------------------

ACCOUNTS = [
    {"id": "en", "name": "Clips EN", "languages": ["en"]},
    {"id": "es", "name": "Clips ES", "languages": ["es"], "credit": "Clip de twitch.tv/{channel}",
     "hashtags": ["clipsenespanol"]},
    {"id": "ja", "languages": ["ja"], "platforms": ["tiktok"],
     "credit": "クリップ元: twitch.tv/{channel}"},
]  # fmt: skip


@pytest.fixture
def accounts(write_config: WriteConfig) -> tuple[Config, sqlite3.Connection, int]:
    path = write_config(
        {
            "channels": [{"name": "alpha", "language": "pt"}],
            "publish": {"accounts": ACCOUNTS},
        }
    )
    config = load_config(path)
    init_db(config.db_path)
    conn = connect(config.db_path)
    return config, conn, add_clip(config, conn, "c1", T0)


def test_account_config_validation() -> None:
    with pytest.raises(ValidationError, match="at most one account"):
        PublishConfig.model_validate({"accounts": [{"id": "a"}, {"id": "b"}]})
    with pytest.raises(ValidationError, match=r"must contain \{channel_url\}"):
        PublishConfig.model_validate({"accounts": [{"id": "a", "credit": "Clip by {streamer}"}]})
    with pytest.raises(ValidationError, match="ISO 639-1"):
        ChannelConfig(name="alpha", language="english")
    settings = PublishConfig.model_validate({"accounts": [*ACCOUNTS, {"id": "rest"}]})
    assert settings.account_for("es").id == "es"  # type: ignore[union-attr]
    assert settings.account_for("de").id == "rest"  # type: ignore[union-attr]
    assert PublishConfig.model_validate({"accounts": ACCOUNTS}).account_for("de") is None


def test_language_precedence(accounts: tuple[Config, sqlite3.Connection, int]) -> None:
    config, conn, clip_id = accounts
    sidecar = config.outbox_dir / "alpha" / "c1.json"
    sidecar.write_text(
        json.dumps({"stream": {"language": "es"}, "captions": {"language": "ja"}}),
        encoding="utf-8",
    )
    row = get_clip(conn, clip_id)
    assert row is not None
    view = view_of(row)
    route = clip_route(config, view, row)
    assert (route.language, route.source, route.account) == ("pt", "channel", None)
    assert clip_route(config, view, row, "en").account.id == "en"  # type: ignore[union-attr]
    no_channel = config.model_copy(update={"channels": ()})
    assert clip_route(no_channel, view, row).source == "twitch"
    sidecar.write_text(json.dumps({"captions": {"language": "ja"}}), encoding="utf-8")
    route = clip_route(no_channel, view, row)
    assert (route.language, route.source, route.account.id) == ("ja", "speech", "ja")  # type: ignore[union-attr]


def test_clip_without_account_is_held_until_a_language_is_chosen(
    accounts: tuple[Config, sqlite3.Connection, int],
) -> None:
    config, conn, clip_id = accounts
    update_clip(config, conn, clip_id, state="approved")
    assert pubs(conn, clip_id) == {}  # pt has no account: held, nothing exported
    assert get_clip(conn, clip_id)["state"] == "approved"  # type: ignore[index]

    update_clip(config, conn, clip_id, state="approved", language="es")
    rows = pubs(conn, clip_id)
    assert set(rows) == {"youtube", "tiktok", "instagram", "facebook"}
    assert {r["account"] for r in rows.values()} == {"es"}
    package = Path(rows["tiktok"]["url"])
    assert package.parent.parent.parent == config.publish_dir / "es"
    caption = (package / "description.txt").read_text(encoding="utf-8")
    assert "twitch.tv" not in caption
    assert "#clipsenespanol" in caption

    # Changing the language moves the clip: the ES packages go, the JA one (TikTok only) comes.
    update_clip(config, conn, clip_id, state="approved", language="ja")
    assert not package.exists()
    live = {
        (r["account"], r["platform"])
        for r in conn.execute("SELECT * FROM publications WHERE state = 'exported'")
    }
    assert live == {("ja", "tiktok")}
    ja = conn.execute("SELECT url FROM publications WHERE account = 'ja'").fetchone()[0]
    assert "twitch.tv" not in (Path(ja) / "description.txt").read_text(encoding="utf-8")
    from peakreel.review.store import ReviewError

    with pytest.raises(ReviewError, match="not a language code"):
        update_clip(config, conn, clip_id, language="english")
    update_clip(config, conn, clip_id, language="")  # clear: back to the channel's (pt)
    assert get_clip(conn, clip_id)["language"] is None  # type: ignore[index]


def test_pacing_is_per_account(accounts: tuple[Config, sqlite3.Connection, int]) -> None:
    config, conn, first = accounts
    second = add_clip(config, conn, "c2", T0 + 1)
    now = 1_795_000_000.0
    for clip_id, language in ((first, "en"), (second, "es")):
        conn.execute("UPDATE clips SET language = ? WHERE id = ?", (language, clip_id))
        conn.commit()
        row = get_clip(conn, clip_id)
        assert row is not None
        queue_clip(config, conn, view_of(row), row, ["tiktok"], now=now)
    assert pubs(conn, first)["tiktok"]["scheduled_at"] == now
    assert pubs(conn, second)["tiktok"]["scheduled_at"] == now  # another account: no wait


def test_review_api_routes_and_previews_languages(
    accounts: tuple[Config, sqlite3.Connection, int],
) -> None:
    config, conn, clip_id = accounts
    conn.close()
    client = TestClient(create_app(config), base_url="http://127.0.0.1")
    (clip,) = client.get("/api/clips").json()
    assert clip["route"] == {"language": "pt", "source": "channel", "account": None}
    held = client.get(f"/api/clips/{clip_id}/posts").json()
    assert held["posts"] == {}
    preview = client.get(f"/api/clips/{clip_id}/posts?language=ja").json()
    assert preview["route"]["account"]["id"] == "ja"
    assert set(preview["posts"]) == {"tiktok"}
    assert client.get(f"/api/clips/{clip_id}/posts?language=x1").status_code == 422
    saved = client.post(f"/api/clips/{clip_id}", json={"language": "en"}).json()
    assert saved["route"]["account"]["id"] == "en"
    assert saved["route"]["source"] == "chosen"
    accounts_json = client.get("/api/settings").json()["accounts"]
    assert [a["id"] for a in accounts_json] == ["en", "es", "ja"]


def test_newest_clip_posts_first_within_spacing_and_the_24h_cap(
    setup: tuple[Config, sqlite3.Connection, int],
) -> None:
    config, conn, first = setup
    config = network_config(config)
    youtube = config.publish.youtube.model_copy(update={"min_spacing_min": 60, "daily_cap": 2})
    config = config.model_copy(
        update={"publish": config.publish.model_copy(update={"youtube": youtube})}
    )
    ids = [first] + [add_clip(config, conn, f"c{i}", T0 + i) for i in range(2, 5)]
    for hours_old, clip_id in zip((4, 3, 2, 1), ids, strict=True):  # the last is the newest
        conn.execute(
            "UPDATE clips SET created_at = ? WHERE id = ?", (T0 - hours_old * 3600, clip_id)
        )
        conn.commit()
        row = get_clip(conn, clip_id)
        assert row is not None
        queue_clip(config, conn, view_of(row), row, ["youtube"], now=T0)
    network = FlakyNetwork("youtube")

    def run(at: float) -> None:
        process_due(config, conn, {"youtube": network}, now=at)  # type: ignore[arg-type]

    run(T0)
    assert network.uploads == [ids[3]]  # the newest clip first, one per spacing
    run(T0 + 1800)
    assert network.uploads == [ids[3]]  # 60 min spacing
    run(T0 + 3600)
    assert network.uploads == [ids[3], ids[2]]
    run(T0 + 7200)
    assert network.uploads == [ids[3], ids[2]]  # 2 in the last 24 h: the cap
    # Past publish.max_wait_h (12 h) after its clip, a waiting post is dropped, not posted late.
    run(T0 + 8.5 * 3600)
    oldest, older = pubs(conn, ids[0])["youtube"], pubs(conn, ids[1])["youtube"]
    assert (oldest["state"], oldest["error"]) == (
        "cancelled",
        "expired: still waiting 12 h after the clip",
    )
    assert older["state"] == "approved"  # 11.5 h: still in time


def test_extra_instagram_accounts_share_a_languages_clips(
    write_config: WriteConfig, memory_keyring: MemoryKeyring
) -> None:
    from peakreel.publish import meta

    for extra in ("en2", "en3"):  # connected (Unified login): they may get clips
        meta.save_page(meta.PageToken(extra, "", meta.UNIFIED_PAGE_NAME, "t", f"IG{extra}", extra))
    en = {"languages": ["en"], "credit": "Clip from {channel_url}"}
    path = write_config(
        {
            "channels": [{"name": "alpha", "language": "en"}],
            "publish": {
                "accounts": [
                    {"id": "en", **en, "platforms": ["youtube", "instagram"]},
                    {"id": "en2", **en, "platforms": ["instagram"]},
                    {"id": "en3", **en, "platforms": ["instagram"]},
                ]
            },
        }
    )
    config = load_config(path)
    init_db(config.db_path)
    conn = connect(config.db_path)
    ids = [add_clip(config, conn, f"c{i}", T0 + i) for i in range(3)]
    for clip_id in ids:
        row = get_clip(conn, clip_id)
        assert row is not None
        queue_clip(config, conn, view_of(row), row, ["youtube", "instagram"], now=T0)
    # YouTube: only the main account has it. Instagram: one clip each, the least busy first.
    assert [pubs(conn, i)["youtube"]["account"] for i in ids] == ["en", "en", "en"]
    assert [pubs(conn, i)["instagram"]["account"] for i in ids] == ["en", "en2", "en3"]

    # Updating a clip's posts keeps its Instagram account (and cancels nothing).
    row = get_clip(conn, ids[1])
    assert row is not None
    queue_clip(config, conn, view_of(row), row, ["youtube", "instagram"], now=T0 + 60)
    states = conn.execute(
        "SELECT account, platform, state FROM publications WHERE clip_id = ? ORDER BY platform",
        (ids[1],),
    ).fetchall()
    assert [tuple(r) for r in states] == [
        ("en2", "instagram", "approved"),
        ("en", "youtube", "approved"),
    ]


def test_an_extra_account_without_a_connection_gets_no_clips(
    write_config: WriteConfig, memory_keyring: MemoryKeyring
) -> None:
    en = {"languages": ["en"], "credit": "Clip from {channel_url}"}
    accounts = [{"id": i, **en, "platforms": ["instagram"]} for i in ("en", "en2")]
    path = write_config(
        {"channels": [{"name": "alpha", "language": "en"}], "publish": {"accounts": accounts}}
    )
    config = load_config(path)
    init_db(config.db_path)
    conn = connect(config.db_path)
    ids = [add_clip(config, conn, f"c{i}", T0 + i) for i in range(2)]
    for clip_id in ids:
        row = get_clip(conn, clip_id)
        assert row is not None
        queue_clip(config, conn, view_of(row), row, ["instagram"], now=T0)
    # en2 waits for its token: both clips go to the main account, none fails on en2.
    assert [pubs(conn, i)["instagram"]["account"] for i in ids] == ["en", "en"]


def test_instagram_posts_doing_well_are_promoted_once(write_config: WriteConfig) -> None:
    from peakreel.publish.promote import promote_once

    path = write_config({
        "channels": [{"name": "alpha", "language": "en"}],
        "publish": {"platforms": ["instagram"], "promote_to": ["youtube"], "accounts": [
            {"id": "en", "languages": ["en"], "platforms": ["youtube", "instagram"]}]},
    })  # fmt: skip
    config = load_config(path)
    init_db(config.db_path)
    conn = connect(config.db_path)
    now = T0 + 10 * 3600
    ids: list[int] = []
    for i, (likes, posted_h_ago) in enumerate([(0, 4), (2, 4), (5, 4), (9, 4), (50, 1)]):
        clip_id = add_clip(config, conn, f"c{i}", T0 + i)
        conn.execute("UPDATE clips SET state = 'approved' WHERE id = ?", (clip_id,))
        pub = conn.execute(
            "INSERT INTO publications (clip_id, account, platform, mode, state, metadata, "
            "remote_id, attempts, created_at, updated_at, published_at) VALUES "
            "(?, 'en', 'instagram', 'public', 'published', '{}', 'm', 0, ?, ?, ?)",
            (clip_id, now, now, now - posted_h_ago * 3600),
        ).lastrowid
        conn.execute(
            "INSERT INTO post_stats (publication_id, checkpoint_h, age_h, read_at, likes, "
            "comments) "
            "VALUES (?, 3, 3, ?, ?, 0)",
            (pub, now, likes),
        )
        ids.append(clip_id)
    conn.commit()
    # Median of the language's posts is 5: only 9 beats it; 50 is too fresh (under 3 h).
    assert promote_once(config, conn, now=now) == [ids[3]]
    assert pubs(conn, ids[3])["youtube"]["state"] == "approved"
    assert "youtube" not in pubs(conn, ids[2]) and "youtube" not in pubs(conn, ids[4])
    assert promote_once(config, conn, now=now) == []  # once only
    conn.execute("UPDATE publications SET state = 'cancelled' WHERE platform = 'youtube'")
    conn.commit()
    assert promote_once(config, conn, now=now) == []  # an expired promotion is not retried
    assert promote_once(config, conn, now=now + 3 * 3600) == [ids[4]]  # read at 3 h: promoted


def test_requeue_brings_back_a_lost_post_with_a_fresh_wait(
    setup: tuple[Config, sqlite3.Connection, int],
) -> None:
    from peakreel.publish.queue import requeue

    config, conn, clip_id = setup
    config = network_config(config)
    conn.execute("UPDATE clips SET created_at = ? WHERE id = ?", (T0 - 20 * 3600, clip_id))
    conn.commit()
    row = get_clip(conn, clip_id)
    assert row is not None
    queue_clip(config, conn, view_of(row), row, ["youtube"], now=T0)
    conn.execute("UPDATE publications SET state = 'failed', error = 'token revoked'")
    conn.commit()
    assert requeue(conn, clip_id, "youtube", now=T0) == 1
    network = FlakyNetwork("youtube")
    process_due(config, conn, {"youtube": network}, now=T0)  # type: ignore[arg-type]
    assert network.uploads == [clip_id]  # 20 h old, but put back now: not dropped as stale
    conn.execute("UPDATE publications SET state = 'cancelled', error = 'Gemini saw sexual content'")
    conn.commit()
    assert requeue(conn, clip_id, "youtube", now=T0) == 0  # never put back


def test_a_rate_limit_while_publishing_an_upload_waits_instead_of_failing(
    setup: tuple[Config, sqlite3.Connection, int],
) -> None:
    config, conn, clip_id = setup
    config = network_config(config)
    row = get_clip(conn, clip_id)
    assert row is not None
    queue_clip(config, conn, view_of(row), row, ["youtube"], now=T0)
    conn.execute("UPDATE publications SET state = 'processing', remote_id = 'C1'")
    conn.commit()
    network = FlakyNetwork("youtube")

    def limited(clip: ClipPackage, remote_id: str | None) -> PublishResult | None:
        raise PublishError("Meta rate limit", retry_after_s=3600)

    network.poll_status = limited  # type: ignore[method-assign]
    process_due(config, conn, {"youtube": network}, now=T0)  # type: ignore[arg-type]
    pub = pubs(conn, clip_id)["youtube"]
    assert (pub["state"], pub["next_attempt_at"]) == ("processing", T0 + 3600)  # not failed


def test_a_language_is_full_when_all_its_instagram_accounts_are_at_the_cap(
    write_config: WriteConfig, memory_keyring: MemoryKeyring
) -> None:
    from peakreel.publish import meta
    from peakreel.publish.queue import full_languages

    for account in ("pt", "pt2", "en"):
        meta.save_page(
            meta.PageToken(account, "", meta.UNIFIED_PAGE_NAME, "t", f"IG{account}", account)
        )
    pt = {"languages": ["pt"], "credit": "Clipe de {channel_url}", "platforms": ["instagram"]}
    path = write_config(
        {
            "channels": [{"name": "alpha", "language": "pt"}],
            "publish": {
                "instagram": {"daily_cap": 2},
                "accounts": [
                    {"id": "pt", **pt}, {"id": "pt2", **pt},
                    {"id": "en", "languages": ["en"], "credit": "Clip from {channel_url}",
                     "platforms": ["instagram"]},
                ],
            },
        }
    )  # fmt: skip
    config = load_config(path)
    init_db(config.db_path)
    conn = connect(config.db_path)

    def posted(account: str, hours_ago: float, n: int) -> None:
        for i in range(n):  # one clip per post: a clip posts once per account
            clip_id = add_clip(config, conn, f"{account}{i}", T0)
            conn.execute(
                "INSERT INTO publications (clip_id, account, platform, mode, state, metadata, "
                "attempts, created_at, updated_at, published_at) "
                "VALUES (?, ?, 'instagram', 'public', 'published', '{}', 0, ?, ?, ?)",
                (clip_id, account, T0, T0, T0 - hours_ago * 3600),
            )
        conn.commit()

    posted("pt", 1, 2)
    assert full_languages(config, conn, now=T0) == set()  # pt2 still has room
    posted("pt2", 1, 2)
    assert full_languages(config, conn, now=T0) == {"pt"}  # both at the cap; en has room
    # One of the posts ages out within the 2 h margin: not full any more.
    conn.execute(
        "UPDATE publications SET published_at = ? WHERE account = 'pt2'", (T0 - 23 * 3600,)
    )
    conn.commit()
    assert full_languages(config, conn, now=T0) == set()
    conn.close()


def test_an_upload_stuck_in_processing_is_uploaded_again(
    setup: tuple[Config, sqlite3.Connection, int],
) -> None:
    config, conn, clip_id = setup
    config = network_config(config)
    row = get_clip(conn, clip_id)
    assert row is not None
    queue_clip(config, conn, view_of(row), row, ["youtube"], now=T0)
    conn.execute(
        "UPDATE publications SET state = 'processing', remote_id = 'C1', published_at = ?",
        (T0 - 25 * 60,),
    )
    conn.commit()
    network = FlakyNetwork("youtube")  # knows nothing of C1: the platform still processing it
    process_due(config, conn, {"youtube": network}, now=T0)  # type: ignore[arg-type]
    pub = pubs(conn, clip_id)["youtube"]
    assert (pub["state"], pub["remote_id"], pub["published_at"]) == ("approved", None, None)
    assert "uploading it again" in pub["error"]
    process_due(config, conn, {"youtube": network}, now=T0 + 1)  # type: ignore[arg-type]
    assert network.uploads == [clip_id]  # a fresh upload


def test_a_post_cancelled_during_a_pass_is_not_uploaded(
    setup: tuple[Config, sqlite3.Connection, int],
) -> None:
    config, conn, first = setup
    config = network_config(config)
    youtube = config.publish.youtube.model_copy(update={"min_spacing_min": 0, "daily_cap": 10})
    config = config.model_copy(
        update={"publish": config.publish.model_copy(update={"youtube": youtube})}
    )
    second = add_clip(config, conn, "c2", T0 + 1)
    conn.execute("UPDATE clips SET created_at = ? WHERE id = ?", (T0 - 60, first))
    conn.commit()
    for clip_id in (first, second):
        row = get_clip(conn, clip_id)
        assert row is not None
        queue_clip(config, conn, view_of(row), row, ["youtube"], now=T0)

    class RejectedMeanwhile(FlakyNetwork):
        def publish(
            self, clip: ClipPackage, meta: PostMetadata, mode: PublishMode
        ) -> PublishResult:
            # While the newest clip uploads, the reviewer rejects the older one.
            other = connect(config.db_path)
            other.execute("UPDATE publications SET state = 'cancelled' WHERE clip_id = ?", (first,))
            other.commit()
            other.close()
            return super().publish(clip, meta, mode)

    network = RejectedMeanwhile("youtube")
    process_due(config, conn, {"youtube": network}, now=T0)  # type: ignore[arg-type]
    assert network.uploads == [second]
    assert pubs(conn, first)["youtube"]["state"] == "cancelled"


def test_a_post_that_failed_after_upload_does_not_use_the_daily_cap(
    setup: tuple[Config, sqlite3.Connection, int],
) -> None:
    from peakreel.publish.queue import _has_room  # pyright: ignore[reportPrivateUsage]

    config, conn, clip_id = setup
    config = network_config(config)
    youtube = config.publish.youtube.model_copy(update={"min_spacing_min": 0, "daily_cap": 1})
    config = config.model_copy(
        update={"publish": config.publish.model_copy(update={"youtube": youtube})}
    )
    conn.execute(
        "INSERT INTO publications (clip_id, account, platform, mode, state, metadata, "
        "attempts, created_at, updated_at, published_at) "
        "VALUES (?, 'main', 'youtube', 'private', 'failed', '{}', 1, ?, ?, ?)",
        (clip_id, T0, T0, T0 - 60),
    )
    conn.commit()
    assert _has_room(conn, config, "main", "youtube", T0)


def test_an_interrupted_upload_is_sent_again_where_uploading_posts_nothing(
    setup: tuple[Config, sqlite3.Connection, int],
) -> None:
    config, conn, clip_id = setup
    config = network_config(config)
    row = get_clip(conn, clip_id)
    assert row is not None
    queue_clip(config, conn, view_of(row), row, ["youtube"], now=T0)
    # Killed mid-upload (a restart): no container id was recorded.
    conn.execute("UPDATE publications SET state = 'uploading', attempts = 1")
    conn.commit()

    class ContainerUpload(FlakyNetwork):
        upload_publishes = False  # like Instagram: the upload only fills a container

    network = ContainerUpload("youtube")
    process_due(config, conn, {"youtube": network}, now=T0 + 60)  # type: ignore[arg-type]
    assert network.uploads == [clip_id]
    assert pubs(conn, clip_id)["youtube"]["state"] == "published"
