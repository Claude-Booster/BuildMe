import json

import pytest

from reusectl_core import models


@pytest.fixture
def rhome(tmp_path, monkeypatch):
    monkeypatch.setenv("REUSE_HOME", str(tmp_path))
    return tmp_path


@pytest.mark.parametrize(
    "mid,expected",
    [
        ("fable", 0),
        ("claude-opus-5-5", 1),
        ("opus", 1),
        ("OPUS", 1),
        ("Claude-Opus-4-8[1m]", 1),
        ("claude-sonnet-5-5", 2),
        ("claude-haiku-4-5", 3),
        ("opusplan", None),
        ("gpt-5", None),
        ("", None),
        (None, None),
        (5, None),
        ("opus-sonnet", None),
    ],
)
def test_rank(rhome, mid, expected):
    assert models.rank(mid) == expected


def test_matrix(rhome):
    assert models.reviewer_ok("opus", "sonnet") == (True, "", False)
    assert models.reviewer_ok("opus", "opus") == (True, "", True)
    ok, why, same = models.reviewer_ok("sonnet", "opus")
    assert not ok and why and not same
    assert models.reviewer_ok("sonnet", "sonnet") == (True, "", True)
    assert models.reviewer_ok("fable", "opus") == (True, "", False)


@pytest.mark.parametrize("creator", [None, "", "mystery-model"])
def test_creator_unknown_floor_still_applies(rhome, creator):
    assert models.reviewer_ok("sonnet", creator) == (True, "", False)
    assert models.reviewer_ok("haiku", creator)[0] is False


def test_haiku_and_unknown_refused(rhome):
    assert models.reviewer_ok("claude-haiku-4-5", "claude-haiku-4-5")[0] is False
    assert models.reviewer_ok("opusplan", None)[0] is False
    assert models.reviewer_ok("", "opus")[0] is False


def test_custom_ranking(rhome):
    (rhome / "config.json").write_text(
        json.dumps({"model_ranking": ["nova", "opus", "sonnet", "haiku"]})
    )
    assert models.rank("nova-1") == 0
    assert models.rank("opus") == 1
    assert models.reviewer_ok("nova-1", "opus") == (True, "", False)


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[]",
        json.dumps({"model_ranking": "opus"}),
        json.dumps({"model_ranking": []}),
        json.dumps({"model_ranking": ["opus", "haiku"]}),  # floor missing
        json.dumps({"model_ranking": ["opus", "opus", "sonnet"]}),
        json.dumps({"model_ranking": ["opus", 5, "sonnet"]}),
        json.dumps({"model_ranking": ["opus", "so nnet"]}),
    ],
)
def test_malformed_config_falls_back(rhome, content):
    (rhome / "config.json").write_text(content)
    assert models.load_ranking() == models.DEFAULT_RANKING
    assert models.reviewer_ok("haiku", None)[0] is False


def test_missing_config(rhome):
    assert models.load_ranking() == models.DEFAULT_RANKING
