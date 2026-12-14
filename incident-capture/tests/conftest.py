"""Helpers shared by the tests. The lab helpers talk to the running lab only."""
import base64
import glob
import json
import os
import ssl
import sys
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def pmm_get(path, params):
    ctx = ssl.create_default_context()
    ctx.check_hostname = False          # the lab server has a self-signed certificate
    ctx.verify_mode = ssl.CERT_NONE
    auth = base64.b64encode(f"{os.environ['PMM_USER']}:{os.environ['PMM_PASS']}".encode()).decode()
    req = urllib.request.Request(f"{os.environ['PMM_URL']}{path}?{urllib.parse.urlencode(params)}",
                                 headers={"Authorization": f"Basic {auth}"})
    with urllib.request.urlopen(req, timeout=20, context=ctx) as r:
        return json.loads(r.read())


def pmm_value(expr):
    result = pmm_get("/prometheus/api/v1/query", {"query": expr})["data"]["result"]
    return float(result[0]["value"][1]) if result else None


def root_query(sql):
    import pymysql
    conn = pymysql.connect(host="127.0.0.1", user="root", password=os.environ["MYSQL_ROOT_PASS"])
    with conn, conn.cursor() as cur:
        cur.execute(sql)
        return cur.fetchone()[0]


def rendered_scrape_config():
    paths = glob.glob("/pmm-tmp/vm_agent/*/vmagentscrapecfg")
    assert len(paths) == 1, f"expected one rendered scrape config, found {paths}"
    return paths[0]
