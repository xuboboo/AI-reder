from datetime import datetime, timedelta, timezone

from app.algorithms.evidence import CandidateObservation, fuse_observations
from app.algorithms.identity import score_identity
from app.algorithms.scheduling import adaptive_next_check
from app.algorithms.versions import clean_version, is_prerelease, normalize_version, version_is_newer


def test_version_engine_handles_semver_and_loose_versions():
    assert clean_version("Version: v1.2.3") == "1.2.3"
    assert normalize_version("v1.2.3") == "1.2.3"
    assert version_is_newer("2026.08.2", "2026.08.1")
    assert is_prerelease("2.0.0-rc.1")
    assert not version_is_newer("1.9.9", "2.0.0")


def test_identity_graph_is_explainable():
    result = score_identity("Visual Studio Code", "Visual Studio Code", "Microsoft", "Microsoft Corporation", "https://code.visualstudio.com", "https://code.visualstudio.com/updates")
    assert result.score > 0.8
    assert result.domain_score == 1.0
    assert result.reasons


def test_evidence_fusion_prefers_newest_credible_consensus():
    now = datetime.now(timezone.utc)
    observations = [
        CandidateObservation("github_release", "GitHub", "1.5.0", identity_score=0.95, published_at=now),
        CandidateObservation("winget", "WinGet", "1.5.0", identity_score=0.94, published_at=now - timedelta(hours=1)),
        CandidateObservation("catalog", "Store", "9.9.9", identity_score=0.3, published_at=now),
    ]
    result = fuse_observations(observations)
    assert result.selected is not None
    assert result.selected.normalized_version == "1.5.0"
    assert result.confidence > 0.75
    assert result.explanation["agreement_count"] == 2


def test_adaptive_scheduler_backs_off_and_accelerates_changes():
    now = datetime.now(timezone.utc)
    changed = adaptive_next_check(item_id="a", base_minutes=360, consecutive_failures=0, changed=True, priority=80, min_minutes=15, max_minutes=43200, now=now)
    failed = adaptive_next_check(item_id="a", base_minutes=360, consecutive_failures=3, changed=False, priority=80, min_minutes=15, max_minutes=43200, now=now)
    assert changed < now + timedelta(minutes=120)
    assert failed > now + timedelta(minutes=1000)


def test_version_ordering_handles_post_dev_local_and_prereleases():
    """PEP440 corner spellings that reach us from store pages and GitHub tags.

    Regression: the comparison key was assembled by hand and (a) ranked a
    pre-release above its own final release, (b) could not order a post/dev
    release against a plain one at all (`None` vs `int` -> TypeError, which
    failed the entire crawl run through _upsert_item), and (c) raised the same
    way on a local-version segment (`str` vs `tuple`).
    """
    # 2.3-1 is PEP440 for 2.3.post1 — a real upgrade, in one direction only.
    assert version_is_newer("2.3-1", "2.3")
    assert not version_is_newer("2.3", "2.3-1")

    # A release candidate is OLDER than the release it precedes.
    assert not version_is_newer("1.0rc1", "1.0")
    assert version_is_newer("1.0", "1.0rc1")
    assert version_is_newer("1.0", "1.0a1")
    assert version_is_newer("1.0", "1.0.dev3")

    # Local segments and epochs must compare instead of raising.
    assert version_is_newer("1.0+build2", "1.0")
    assert version_is_newer("1!1.0", "9.9")

    # Trailing-zero padding is still the same release, in both spellings.
    assert not version_is_newer("8.3.0.0", "8.3")
    assert not version_is_newer("8.3", "8.3.0.0")


def test_version_prefix_and_core_rescue() -> None:
    """2026-09 audit regressions: product names must survive clean_version,
    annotated releases must compare against their numeric core, and
    prerelease markers must be delimiter-anchored."""
    # A word-initial "v" is not a version prefix ("VLC 3.0.2" used to become
    # "LC 3.0.2", which then ranked below every valid version forever).
    assert clean_version("VLC 3.0.2") == "VLC 3.0.2"
    assert clean_version("VirtualBox-7.0.6") == "VirtualBox-7.0.6"
    # Real prefixes still strip, in every historical spelling.
    assert clean_version("v1.2.3") == "1.2.3"
    assert clean_version("v 1.2") == "1.2"
    assert clean_version("v-1.2") == "1.2"
    assert clean_version("Version: 1.2") == "1.2"
    assert clean_version("ver-1.2") == "1.2"
    assert clean_version("build:2.0") == "2.0"

    # Annotated releases: the numeric core rescues "1.2.3 (build 456)" out of
    # the always-lose tier, so a store flipping between plain and annotated
    # spellings neither mints phantom updates nor misses real ones.
    assert version_is_newer("1.2.4", "1.2.3 (build 456)")
    assert not version_is_newer("1.2.3 (build 456)", "1.2.3")
    assert not version_is_newer("1.2.3 (build 456)", "1.2.4")
    # A codename without a leading core still cannot outrank a real release.
    assert not version_is_newer("beta-9.9", "1.0")

    # Prerelease markers are delimiter-anchored, not substrings.
    assert not is_prerelease("Express 12.0")
    assert not is_prerelease("rclone 1.2")
    assert is_prerelease("1.0-beta")
    assert is_prerelease("2.0-nightly")
