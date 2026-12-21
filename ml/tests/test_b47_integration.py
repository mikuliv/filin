"""Интеграция B4 с локальным сенсором и повторный расчёт B7."""
from copy import deepcopy
import os

import pytest

from ml.experiments import campaign_b47 as c, report_b47 as report


def test_results():
    data = c.b.read(report.PUBLIC)
    report.verify(data)
    assert report.REPORT.read_text("utf8") == report.report(data)
    assert report.CHART.read_text("utf8") == report.charts(data)
    bad = deepcopy(data)
    bad["holdout"]["C2"]["fp"] += 1
    with pytest.raises(ValueError,match="metric"):
        report.verify(bad)
    bad = deepcopy(data)
    bad["holdout_rows"][0]["pcap"] = data["inventory"][0]["pcap"]
    with pytest.raises(ValueError,match="duplicate"):
        report.verify(bad)


@pytest.mark.docker_integration
def test_internal_http_replay(tmp_path):
    """Реальный Zeek читает только копию штатного захвата, без сетевого доступа."""
    if os.environ.get("FILIN_RUN_DOCKER_INTEGRATION") != "1":
        pytest.skip("requires local B4 pilot and Docker")
    import shutil
    import uuid
    item = next(c.plan("pilot"))
    path = c.verify_group(c.ROOT/item["id"], item, replay=True)
    metadata = c.b.read(path/"metadata.json")
    image = metadata["info"]["images"]["zeek"]
    case = path/"0"
    shutil.copyfile(case/"capture/traffic.pcap",tmp_path/"traffic.pcap")
    c.docker("run","--rm","--pull","never","--network","none","--cap-drop","ALL",
             "--memory","512m","--cpus","1","--pids-limit","128","--name","filin-b47-"+uuid.uuid4().hex,
             "-v",str(tmp_path.resolve())+":/work","-w","/work",image,
             "/usr/local/zeek/bin/zeek","-C","-r","traffic.pcap","LogAscii::use_json=T")
    def stable(log):
        return [{k:v for k,v in row.items() if k not in ("uid","resp_fuids","orig_fuids")}
                for row in c.lab.parse_zeek_log(log)]
    for name in ("conn.log","http.log"):
        assert stable(case/"zeek"/name) == stable(tmp_path/name)
