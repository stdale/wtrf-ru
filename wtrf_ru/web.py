"""Tiny built-in web dashboard (stdlib only): open http://127.0.0.1:8080.

Bind to 0.0.0.0 (``--web 0.0.0.0:8080``) to view it from a phone/tablet on
the same network.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

log = logging.getLogger(__name__)

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ADS-B unknown aircraft</title>
<style>
:root{--bg:#0f1216;--fg:#e6e8eb;--mut:#8a939e;--line:#262b33;--flag:#ff5d5d;--ok:#4fb477;--pend:#d9a441}
@media (prefers-color-scheme: light){:root{--bg:#f7f7f5;--fg:#1d2126;--mut:#5f6872;--line:#dcdfe3}}
body{margin:0;font:14px/1.4 -apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--fg)}
header{padding:12px 16px;border-bottom:1px solid var(--line);display:flex;gap:24px;flex-wrap:wrap;align-items:baseline}
header h1{font-size:16px;margin:0}
.mut{color:var(--mut)} .flag{color:var(--flag);font-weight:600} .ok{color:var(--ok)} .pend{color:var(--pend)}
main{display:grid;grid-template-columns:minmax(280px,420px) 1fr;gap:16px;padding:16px}
@media (max-width:900px){main{grid-template-columns:1fr}}
canvas{width:100%;aspect-ratio:1;background:transparent}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{padding:4px 8px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}
th{font-weight:600;color:var(--mut);font-size:12px}
tr.flagged td{background:rgba(255,93,93,.08)}
h2{font-size:14px;margin:16px 0 6px}
a{color:inherit}
</style></head><body>
<header><h1>ADS-B unknown aircraft</h1><span id="sum" class="mut"></span><span id="obs" class="mut"></span>
<a class="mut" href="/api/flagged.csv">download flagged CSV</a></header>
<main><section><canvas id="radar" width="800" height="800"></canvas>
<div class="mut" id="legend">Rings every 50 km · <span class="flag">● flagged</span> · <span class="ok">● known</span> · <span class="pend">● checking</span></div>
<h2>Recent flags</h2><table id="flags"></table></section>
<section><h2>Tracked now</h2><table id="ac"></table>
<h2>Flag history (all sessions)</h2><table id="hist"></table></section></main>
<script>
const $=id=>document.getElementById(id);
const fmt=(v,d=0)=>v==null?'':Number(v).toFixed(d);
const t=s=>s?new Date(s*1000).toLocaleTimeString():'';
const dt=s=>s?new Date(s*1000).toLocaleString():'';
const cls=a=>a.flagged?'flag':a.lookup_status==='known'?'ok':'pend';
const status=a=>a.flagged?'⚑ no public info':a.lookup_status==='known'?(a.lookup_info&&(a.lookup_info.registration||a.lookup_info.type)||'known'):a.lookup_status;
function radar(st){const c=$('radar'),g=c.getContext('2d'),W=c.width,R=W/2-20;g.clearRect(0,0,W,W);
 const fg=getComputedStyle(document.body).color;g.strokeStyle='rgba(128,128,128,.35)';g.fillStyle=fg;g.font='22px sans-serif';
 const ac=st.aircraft.filter(a=>a.range_m!=null);const maxKm=Math.max(100,Math.ceil(Math.max(0,...ac.map(a=>a.range_m/1000))/50)*50);
 for(let k=50;k<=maxKm;k+=50){g.beginPath();g.arc(W/2,W/2,R*k/maxKm,0,7);g.stroke();g.fillText(k+' km',W/2+4,W/2-R*k/maxKm+22)}
 ['N','E','S','W'].forEach((d,i)=>{const a=i*Math.PI/2;g.fillText(d,W/2+Math.sin(a)*(R+8)-7,W/2-Math.cos(a)*(R+8)+8)});
 for(const a of ac){const r=R*a.range_m/1000/maxKm,b=a.bearing*Math.PI/180,x=W/2+Math.sin(b)*r,y=W/2-Math.cos(b)*r;
  g.fillStyle=getComputedStyle(document.documentElement).getPropertyValue(a.flagged?'--flag':a.lookup_status==='known'?'--ok':'--pend');
  g.beginPath();g.arc(x,y,a.flagged?9:6,0,7);g.fill();g.fillStyle=fg;g.fillText((a.callsign||a.icao),x+10,y-8)}}
async function tick(){try{const st=await (await fetch('/api/state')).json();const s=st.stats;
 $('sum').textContent=`${st.aircraft.length} tracked · ${s.known} known · ${s.unknown} flagged · ${s.frames} frames · source ${st.source}`;
 const o=st.observer;$('obs').textContent=o?`observer ${o.lat.toFixed(4)}, ${o.lon.toFixed(4)} (${o.source})  GPS: ${st.gps.status}${st.gps.satellites?' · '+st.gps.satellites+' sats':''}${st.gps.clock_offset_s!=null?' · clock offset '+st.gps.clock_offset_s+' s':''}`:'no observer location (range/bearing unavailable)';
 const rows=st.aircraft.sort((a,b)=>(b.flagged-a.flagged)||((a.range_m??1e12)-(b.range_m??1e12)));
 $('ac').innerHTML='<tr><th>ICAO</th><th>Callsign</th><th>Status</th><th>Alt ft</th><th>Spd kt</th><th>Range km</th><th>Bearing</th><th>Squawk</th><th>RSSI</th><th>Msgs</th></tr>'+
  rows.map(a=>`<tr class="${a.flagged?'flagged':''}"><td>${a.icao}</td><td>${a.callsign||''}</td><td class="${cls(a)}">${status(a)}</td><td>${a.altitude??''}</td><td>${fmt(a.speed)}</td><td>${a.range_m!=null?fmt(a.range_m/1000,1):''}</td><td>${a.bearing!=null?fmt(a.bearing)+'° '+a.compass:''}</td><td>${a.squawk||''}</td><td>${fmt(a.rssi,1)}</td><td>${a.messages}</td></tr>`).join('');
 $('flags').innerHTML='<tr><th>Time</th><th>ICAO</th><th>Callsign</th><th>Where</th><th>Hint</th></tr>'+st.recent_flags.map(f=>`<tr><td>${t(f.time)}</td><td class="flag">${f.icao}</td><td>${f.callsign||''}</td><td>${f.range_km!=null?f.range_km+' km '+f.compass:''}</td><td>${f.country_hint||''} ${f.n_number_hint||''}</td></tr>`).join('');
 radar(st)}catch(e){$('sum').textContent='disconnected'}}
async function hist(){const rows=await (await fetch('/api/flagged')).json();
 $('hist').innerHTML='<tr><th>ICAO</th><th>Callsigns</th><th>First seen</th><th>Last seen</th><th>Sightings</th><th>Closest</th><th>Alt range</th><th>Hint</th></tr>'+rows.map(r=>`<tr><td class="flag">${r.icao}</td><td>${r.callsigns||''}</td><td>${dt(r.first_seen)}</td><td>${dt(r.last_seen)}</td><td>${r.sightings}</td><td>${r.min_range_m!=null?fmt(r.min_range_m/1000,1)+' km @ '+fmt(r.min_range_bearing)+'°':''}</td><td>${r.min_alt??''}–${r.max_alt??''}</td><td>${r.country_hint||''} ${r.n_number_hint||''}</td></tr>`).join('')}
tick();hist();setInterval(tick,2000);setInterval(hist,15000);
</script></body></html>"""


def start_web(app, bind: str) -> ThreadingHTTPServer:
    host, _, port = bind.rpartition(":")
    host = host or "127.0.0.1"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # silence
            pass

        def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                return self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            if path == "/api/state":
                return self._send(200, json.dumps(app.state(), default=_json_default).encode(), "application/json")
            if path == "/api/flagged":
                rows = app.store.flagged_rows()
                for r in rows:
                    r.pop("lookup", None)
                return self._send(200, json.dumps(rows, default=str).encode(), "application/json")
            if path.startswith("/api/track/"):
                return self._send(200, json.dumps(app.store.track(path.rsplit("/", 1)[1])).encode(),
                                  "application/json")
            if path == "/api/flagged.csv":
                fd, tmp = tempfile.mkstemp(suffix=".csv")
                os.close(fd)
                try:
                    app.store.export_csv(tmp)
                    with open(tmp, "rb") as f:
                        body = f.read()
                finally:
                    os.unlink(tmp)
                return self._send(200, body, "text/csv",
                                  {"Content-Disposition": "attachment; filename=flagged_aircraft.csv"})
            return self._send(404, b"not found", "text/plain")

    server = ThreadingHTTPServer((host, int(port)), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="web", daemon=True).start()
    log.info("dashboard on http://%s:%s/", "localhost" if host in ("0.0.0.0", "127.0.0.1") else host, port)
    return server


def _json_default(o):
    if isinstance(o, set):
        return sorted(o)
    return str(o)
