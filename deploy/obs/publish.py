"""Make the public crew dashboard public (idempotent) and remember its link token for the site.

  set -a; . ./.env; set +a; python3 deploy/obs/publish.py [grafana url]

Only dmi-crew is shared. Its operator-only panels (ids 90 and up: spend breakdowns, models, logs) are hidden by dmi
from everyone who has not logged in at /dashboard/login."""
import base64
import ipaddress
import json
import os
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

GRAFANA = (sys.argv[1] if len(sys.argv) > 1 else "http://192.168.70.197:3000/activity").rstrip("/")
AUTH = base64.b64encode(f"admin:{os.environ['GRAFANA_ADMIN_PASSWORD']}".encode()).decode()
OUT = Path(__file__).resolve().parents[2] / ".dmi" / "obs" / "public.json"


def on_this_machine(host):
    """Whether host is an IP address of this machine (traffic to it never leaves it). A name isn't accepted: it would
    be looked up again for the request, and could answer differently then."""
    try:
        address = ipaddress.ip_address(host)
        with socket.socket(socket.AF_INET6 if address.version == 6 else socket.AF_INET) as probe:
            probe.bind((str(address), 0))
        return True
    except (ValueError, OSError):
        return False


if urlsplit(GRAFANA).scheme != "https" and not on_this_machine(urlsplit(GRAFANA).hostname or ""):
    sys.exit(f"refusing to send the Grafana admin password in clear to {GRAFANA}: use https, or this machine's IP address")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise urllib.error.HTTPError(args[0].full_url, args[2], "refusing a redirect: the password goes only to "
                                     "the Grafana address given", args[4], None)


def call(path, body=None, method=None):
    request = urllib.request.Request(GRAFANA + path, data=json.dumps(body).encode() if body is not None else None, method=method,
                                 headers={"Authorization": "Basic " + AUTH, "Content-Type": "application/json"})
    return json.load(urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect).open(request))


existing = {shared["dashboardUid"]: shared for shared in call("/api/dashboards/public-dashboards").get("publicDashboards", [])}
SETTINGS = {"isEnabled": True, "share": "public", "timeSelectionEnabled": False, "annotationsEnabled": False}
if "dmi-crew" in existing:   # no time picker: visitors can't ask for years of history from the snapshot
    public = call(f"/api/dashboards/uid/dmi-crew/public-dashboards/{existing['dmi-crew']['uid']}", SETTINGS, "PATCH")
else:
    public = call("/api/dashboards/uid/dmi-crew/public-dashboards", SETTINGS)
OUT.parent.mkdir(parents=True, exist_ok=True)
OUT.write_text(json.dumps({"token": public["accessToken"]}))
print("public dashboard token saved to", OUT)
