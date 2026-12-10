import hashlib
import json

import pytest

from eplan_mcp.viewer import SAMPLE, inspect_export


def test_viewer_preserves_explicit_fields_and_provenance():
    result = inspect_export(SAMPLE, ".xml", "sample.xml")
    assert result["sha256"] == hashlib.sha256(SAMPLE).hexdigest()
    assert len(result["records"]) == 6
    assert result["records"][2]["air"] == "-FRL1 / 5.5 bar"
    assert result["records"][0]["air"] == ""
    assert json.loads(json.dumps(result)) == result


@pytest.mark.parametrize("data", [b'<!DOCTYPE a [<!ENTITY x "secret">]><a/>', b"<Project>", b"<Project/>"])
def test_viewer_rejects_unsafe_or_unmapped_xml(data):
    with pytest.raises(ValueError):
        inspect_export(data, ".xml", "bad.xml")


def test_viewer_csv_preserves_addresses_and_rejects_bad_width():
    result = inspect_export(b"tag,ip,io\n-A1,192.0.2.10,DI 0.0\n", ".csv", "devices.csv")
    assert result["records"][0]["io"] == "DI 0.0"
    for data in (b"tag,tag\na,b\n", b"tag,ip\na\n", b"tag\na,b\n"):
        with pytest.raises(ValueError):
            inspect_export(data, ".csv", "bad.csv")
