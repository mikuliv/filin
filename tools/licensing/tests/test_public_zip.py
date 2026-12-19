from pathlib import Path
import json

import pytest

from tools.licensing.public_zip import PROFILE, check_paths, selection


@pytest.mark.parametrize("names", [
    ["../x"], ["/x"], ["a\\x"], ["C:/x"], ["file:ads"], ["CON.txt"],
    ["x", "x"], ["a/x", "A/y"], ["a", "a/x"], ["a. "], ["é", "e\u0301"],
])
def test_unsafe_paths(names):
    with pytest.raises(ValueError):
        check_paths(names)


def test_profile():
    root = Path(__file__).resolve().parents[3]
    profile = json.loads((root / PROFILE).read_bytes())
    for name in selection(profile):
        assert (root / name).is_file()
    for name in ["runtime/.env", "data.pcap", "backup.sqlite3", "a/handoff.md"]:
        with pytest.raises(ValueError):
            selection({**profile, "includes": sorted(profile["includes"] + [name])})
