from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse
from datetime import datetime, timezone
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import time
import urllib.request
import urllib.error

import psycopg

HOST = "0.0.0.0"
PORT = int(os.environ.get("PORT", "10000"))

DATABASE_URL = os.environ.get("DATABASE_URL", "")
BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "")
BREVO_SENDER_EMAIL = os.environ.get("BREVO_SENDER_EMAIL", "")
BREVO_SENDER_NAME = os.environ.get("BREVO_SENDER_NAME", "SHUTTLELYZE")
DASHBOARD_READ_KEY = os.environ.get("DASHBOARD_READ_KEY", "")

OTP_SECONDS = 300
RESEND_SECONDS = 60
MAX_ATTEMPTS = 5
TOKEN_HOURS = 12


def check_config():
    missing = []
    for name, value in [
        ("DATABASE_URL", DATABASE_URL),
        ("BREVO_API_KEY", BREVO_API_KEY),
        ("BREVO_SENDER_EMAIL", BREVO_SENDER_EMAIL),
        ("DASHBOARD_READ_KEY", DASHBOARD_READ_KEY),
    ]:
        if not value:
            missing.append(name)

    if missing:
        raise RuntimeError("Missing environment variables: " + ", ".join(missing))


def db():
    return psycopg.connect(DATABASE_URL)


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS gps_locations (
                id BIGSERIAL PRIMARY KEY,
                email TEXT NOT NULL,
                latitude DOUBLE PRECISION NOT NULL,
                longitude DOUBLE PRECISION NOT NULL,
                accuracy DOUBLE PRECISION,
                speed DOUBLE PRECISION,
                heading DOUBLE PRECISION,
                recorded_at TIMESTAMPTZ NOT NULL
            )
        """)
        conn.execute("""
            ALTER TABLE gps_locations
            ADD COLUMN IF NOT EXISTS session_id TEXT
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS gps_device_sessions (
                session_id TEXT PRIMARY KEY,
                email TEXT NOT NULL,
                started_at TIMESTAMPTZ NOT NULL,
                ended_at TIMESTAMPTZ
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS gps_locations_email_id_idx
            ON gps_locations(email, id DESC)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS gps_locations_session_id_idx
            ON gps_locations(session_id, id DESC)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS gps_device_sessions_active_idx
            ON gps_device_sessions(email, started_at DESC)
            WHERE ended_at IS NULL
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS gps_otp_challenges (
                email TEXT PRIMARY KEY,
                otp_hash TEXT NOT NULL,
                salt TEXT NOT NULL,
                expires_at DOUBLE PRECISION NOT NULL,
                sent_at DOUBLE PRECISION NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS gps_app_otp_challenges (
                email TEXT PRIMARY KEY,
                otp_hash TEXT NOT NULL,
                salt TEXT NOT NULL,
                expires_at DOUBLE PRECISION NOT NULL,
                sent_at DOUBLE PRECISION NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS gps_device_tokens (
                token_hash TEXT PRIMARY KEY,
                email TEXT NOT NULL,
                expires_at DOUBLE PRECISION NOT NULL,
                created_at DOUBLE PRECISION NOT NULL
            )
        """)


def send_otp(email, otp):
    payload = {
        "sender": {
            "name": BREVO_SENDER_NAME,
            "email": BREVO_SENDER_EMAIL
        },
        "to": [{"email": email}],
        "subject": "SHUTTLELYZE Email Verification",
        "textContent": (
            f"Your SHUTTLELYZE OTP is {otp}. "
            "It expires in five minutes. Do not share it."
        )
    }

    request = urllib.request.Request(
        "https://api.brevo.com/v3/smtp/email",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "api-key": BREVO_API_KEY,
            "accept": "application/json",
            "content-type": "application/json"
        },
        method="POST"
    )

    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return 200 <= response.status < 300
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace").strip()
        try:
            parsed = json.loads(body)
            safe_details = {
                key: parsed[key]
                for key in ("code", "message", "error", "errorCode")
                if key in parsed
            }
            details = json.dumps(safe_details, ensure_ascii=False)
        except Exception:
            details = "(Brevo returned a non-JSON error response)"

        print(f"[OTP] Brevo HTTP {exc.code}; details: {details}", flush=True)
        raise RuntimeError(
            f"Brevo rejected the request (HTTP {exc.code}). "
            "Check Render Logs for the Brevo error details."
        ) from None
    except Exception:
        raise RuntimeError("Could not connect to Brevo.") from None


PHONE_PAGE = r"""
<!DOCTYPE html>
<html>
<head>
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SHUTTLELYZE Driver GPS</title>
<style>
*{box-sizing:border-box}
body{font-family:Arial;background:#101827;color:white;padding:18px;
max-width:520px;margin:25px auto}
.card{background:#1e293b;padding:22px;border-radius:16px}
input,button{width:100%;padding:14px;margin:9px 0;border-radius:9px;
font-size:16px}
input{background:#0f172a;color:white;border:1px solid #64748b}
button{border:0;background:#f97316;color:#111827;font-weight:bold}
.stop{background:#dc2626;color:white}
.small{color:#cbd5e1;font-size:14px;line-height:1.5}
#status{padding:12px;background:#0f172a;border-radius:9px;margin-top:12px}
.hidden{display:none}
</style>
</head>
<body>
<div class="card">
<h2>SHUTTLELYZE</h2>
<h3>Driver GPS Tracker</h3>
<p class="small">Verify your email before starting GPS tracking.</p>
<label>Email address</label>
<input id="email" type="email" placeholder="Enter your email">
<button onclick="sendOTP()">SEND EMAIL OTP</button>
<div id="verify" class="hidden">
<label>Six-digit OTP</label>
<input id="otp" inputmode="numeric" maxlength="6" placeholder="Enter OTP">
<button onclick="verifyOTP()">VERIFY EMAIL</button>
</div>
<div id="tracking" class="hidden">
<p class="small">Email verified successfully.</p>
<button onclick="startTracking()">START GPS TRACKING</button>
<button class="stop" onclick="stopTracking()">STOP TRACKING</button>
</div>
<div id="status">Enter your email address to begin.</div>
<p id="details" class="small"></p>
</div>
<script>
let token=null,watchId=null,lastSent=0;
function status(message){
 document.getElementById("status").textContent=message;
}
async function api(path,data,auth=false){
 const headers={"Content-Type":"application/json"};
 if(auth)headers["Authorization"]="Bearer "+token;
 const response=await fetch(path,{
  method:"POST",headers:headers,body:JSON.stringify(data)
 });
 const result=await response.json();
 if(!response.ok)throw new Error(result.error||"Request failed");
 return result;
}
async function sendOTP(){
 const email=document.getElementById("email").value.trim();
 if(!email){status("Enter your email address.");return;}
 status("Sending OTP...");
 try{
  await api("/api/request-otp",{email:email});
  document.getElementById("verify").classList.remove("hidden");
  status("OTP sent. Check your inbox and spam folder.");
 }catch(e){status(e.message);}
}
async function verifyOTP(){
 const email=document.getElementById("email").value.trim();
 const otp=document.getElementById("otp").value.trim();
 if(!/^\d{6}$/.test(otp)){status("Enter the six-digit OTP.");return;}
 status("Verifying OTP...");
 try{
  const result=await api("/api/verify-otp",{email:email,otp:otp});
  token=result.token;
  document.getElementById("verify").classList.add("hidden");
  document.getElementById("tracking").classList.remove("hidden");
  status("Email verified. GPS tracking is ready.");
 }catch(e){status(e.message);}
}
function startTracking(){
 if(!token){status("Verify your email first.");return;}
 if(!navigator.geolocation){
  status("GPS is not supported by this browser.");return;
 }
 if(watchId!==null)navigator.geolocation.clearWatch(watchId);
 status("Waiting for GPS permission...");
 watchId=navigator.geolocation.watchPosition(async position=>{
  if(Date.now()-lastSent<2000)return;
  lastSent=Date.now();
  const c=position.coords;
  try{
   await api("/api/location",{
    latitude:c.latitude,longitude:c.longitude,accuracy:c.accuracy,
    speed:c.speed,heading:c.heading
   },true);
   status("GPS location sent successfully.");
   document.getElementById("details").textContent=
    "Latitude: "+c.latitude.toFixed(6)+" | Longitude: "+
    c.longitude.toFixed(6)+" | Accuracy: "+Math.round(c.accuracy)+" m"+
    (c.speed==null?"":" | Speed: "+(c.speed*3.6).toFixed(1)+" km/h");
  }catch(e){status(e.message);}
 },error=>{status("GPS error: "+error.message);},
 {enableHighAccuracy:true,maximumAge:1000,timeout:20000});
}
function stopTracking(){
 if(watchId!==null){
  navigator.geolocation.clearWatch(watchId);watchId=null;
 }
 status("GPS tracking stopped.");
}
</script>
</body>
</html>
"""


DASHBOARD_PAGE = r"""
<!DOCTYPE html>
<html>
<head>
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SHUTTLELYZE Live GPS Dashboard</title>
<link rel="stylesheet"
 href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<style>
*{box-sizing:border-box}
body{
 margin:0;
 background:linear-gradient(rgba(8,15,30,.72),rgba(8,15,30,.78)),
 url('/assets/lpu-building.png') center center / cover fixed no-repeat;
 color:white;font-family:Arial,sans-serif
}
header{
 padding:18px 22px;
 background:rgba(30,41,59,.70);
 backdrop-filter:blur(10px);
 -webkit-backdrop-filter:blur(10px);
}
h2{margin:0;color:#fb923c}
main{padding:18px;max-width:1200px;margin:auto}
.panel{
 background:rgba(30,41,59,.70);
 backdrop-filter:blur(9px);
 -webkit-backdrop-filter:blur(9px);
 border:1px solid rgba(255,255,255,.10);
 padding:18px;border-radius:14px;margin-bottom:15px
}
input,button{padding:12px;border-radius:8px;font-size:15px}
input{background:#0f172a;color:white;border:1px solid #64748b;width:min(100%,420px)}
button{background:#f97316;border:0;font-weight:bold;cursor:pointer}
#map{height:65vh;min-height:380px;border-radius:12px}
.metrics{display:flex;gap:12px;flex-wrap:wrap}
.metric{
 background:rgba(15,23,42,.62);
 backdrop-filter:blur(7px);
 -webkit-backdrop-filter:blur(7px);
 padding:13px;border-radius:9px;min-width:145px;flex:1
}
.metric strong{display:block;color:#fb923c;font-size:20px;margin-top:7px}
.muted{color:#cbd5e1;font-size:14px}
#status{margin-top:10px;color:#cbd5e1}
.actions{display:flex;gap:10px;flex-wrap:wrap;margin-top:14px}
.actions button{flex:1;min-width:180px}
button.secondary{background:#334155;color:white}
button.danger{background:#dc2626;color:white}
.history-wrap{overflow-x:auto}
table{width:100%;border-collapse:collapse;min-width:620px}
th,td{text-align:left;padding:11px 9px;border-bottom:1px solid #334155;font-size:13px}
th{color:#fb923c}
.empty{color:#cbd5e1;padding:12px 0}
</style>
</head>
<body>
<header><h2>SHUTTLELYZE — LIVE GPS</h2>
<div class="muted">Separate phone tracking dashboard</div></header>
<main>
<div class="panel">
<h3>Dashboard access</h3>
<input id="key" type="password" placeholder="Enter dashboard access key">
<button onclick="connect()">CONNECT</button>
<div id="status">Enter your dashboard key to view GPS data.</div>
</div>
<div class="panel">
<div class="metrics">
<div class="metric">Speed<strong id="speed">--</strong></div>
<div class="metric">Accuracy<strong id="accuracy">--</strong></div>
<div class="metric">Latitude<strong id="latitude">--</strong></div>
<div class="metric">Longitude<strong id="longitude">--</strong></div>
</div>
<div class="metrics" style="margin-top:12px">
<div class="metric">Distance<strong id="distance">--</strong></div>
<div class="metric">Estimated Arrival<strong id="eta">--</strong></div>
</div>
<p class="muted" id="updated">Waiting for GPS data.</p>
<div class="actions">
<button class="danger" onclick="resetLocation()">↻ RESET LOCATION / NEW SESSION</button>
<button class="secondary" onclick="loadHistory()">◷ DEVICE HISTORY</button>
<button onclick="enableDestinationSelection()">TRACK</button>
</div>
<p class="muted">Reset starts a new tracking session. Previous GPS records are kept.</p>
</div>
<div class="panel"><div id="map"></div></div>
<div class="panel" id="history">
<h3>Device History — Last 10 Locations</h3>
<p class="muted" id="historyStatus">Connect to load recent GPS records.</p>
<div class="history-wrap">
<table>
<thead><tr><th>#</th><th>User / Email</th><th>Date &amp; Time</th><th>Latitude</th><th>Longitude</th><th>Accuracy</th><th>Speed</th></tr></thead>
<tbody id="historyRows"><tr><td colspan="7" class="empty">No history loaded.</td></tr></tbody>
</table>
</div>
</div>
</main>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script>
let dashboardKey="",marker=null,trail=null,accuracyCircle=null,map=null;
let timer=null,trackMode=false,destinationMarker=null,routeLine=null;
let selectedDestination=null,lastRouteOrigin=null,lastRouteAt=0,routeBusy=false;
let currentSpeedKmh=null,currentDistanceKm=null;
function updateArrivalEstimate(){
 const eta=document.getElementById("eta");
 if(currentDistanceKm===null){
  eta.textContent="--";
 }else if(currentSpeedKmh===null||currentSpeedKmh<=0){
  eta.textContent="Waiting for movement";
 }else{
  const minutes=Math.ceil((currentDistanceKm/currentSpeedKmh)*60);
  eta.textContent=minutes+" min";
 }
}
function setStatus(text){
 document.getElementById("status").textContent=text;
}
function setupMap(){
 if(map)return;
 map=L.map("map").setView([31.255,75.705],15);
 L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png",{
  maxZoom:19,attribution:"&copy; OpenStreetMap contributors"
 }).addTo(map);
 map.on("click",async event=>{
  if(!trackMode)return;
  trackMode=false;
  map.getContainer().style.cursor="";
  if(!marker){setStatus("Waiting for live vehicle GPS before calculating the route.");return;}
  await setDestination(event.latlng);
 });
}
function enableDestinationSelection(){
 if(!dashboardKey){setStatus("Connect with your dashboard key first.");return;}
 if(!map){setupMap();}
 trackMode=true;
 map.getContainer().style.cursor="crosshair";
 setStatus("TRACK is ready. Click your destination on the map.");
 document.getElementById("map").scrollIntoView({behavior:"smooth",block:"center"});
}
async function setDestination(destination){
 selectedDestination=L.latLng(destination);
 if(destinationMarker)map.removeLayer(destinationMarker);
 if(routeLine)map.removeLayer(routeLine);
 destinationMarker=L.marker(selectedDestination).addTo(map)
  .bindPopup("Selected destination").openPopup();
 lastRouteOrigin=null;
 await calculateSelectedRoute(true);
}
function routeDistanceMeters(a,b){
 const radians=value=>value*Math.PI/180;
 const dLat=radians(b.lat-a.lat),dLng=radians(b.lng-a.lng);
 const value=Math.sin(dLat/2)**2+
  Math.cos(radians(a.lat))*Math.cos(radians(b.lat))*Math.sin(dLng/2)**2;
 return 6371000*2*Math.atan2(Math.sqrt(value),Math.sqrt(1-value));
}
async function calculateSelectedRoute(fitMap=false){
 if(!selectedDestination||!marker||routeBusy)return;
 routeBusy=true;
 try{
  const start=marker.getLatLng();
  const destination=selectedDestination;
  const url="https://router.project-osrm.org/route/v1/driving/"+
   start.lng+","+start.lat+";"+destination.lng+","+destination.lat+
   "?overview=full&geometries=geojson";
  const response=await fetch(url);
  const result=await response.json();
  if(!response.ok||!result.routes||!result.routes.length)
   throw new Error("No driving route found for this destination.");
  const route=result.routes[0];
  const km=route.distance/1000;
  currentDistanceKm=km;
  document.getElementById("distance").textContent=km.toFixed(2)+" km";
  updateArrivalEstimate();
  if(routeLine)map.removeLayer(routeLine);
  routeLine=L.geoJSON(route.geometry,{style:{color:"#f97316",weight:5,opacity:.9}}).addTo(map);
  if(destinationMarker){
   destinationMarker.bindPopup("DESTINATION<br>Road distance: "+km.toFixed(2)+
    " km<br>Estimated time: "+document.getElementById("eta").textContent).openPopup();
  }
  if(fitMap)map.fitBounds(routeLine.getBounds(),{padding:[35,35]});
  lastRouteOrigin=start;
  lastRouteAt=Date.now();
  setStatus("Destination selected. Road distance: "+km.toFixed(2)+
   " km. Arrival time is calculated using the vehicle's live speed.");
 }catch(error){
  setStatus("Waiting for route calculation.");
 }finally{
  routeBusy=false;
 }
}
function refreshSelectedRouteIfNeeded(point){
 if(!selectedDestination||!marker||routeBusy)return;
 const now=Date.now();
 const moved=lastRouteOrigin?routeDistanceMeters(lastRouteOrigin,marker.getLatLng()):Infinity;
 if(moved>=30||now-lastRouteAt>=30000){
  calculateSelectedRoute(false);
 }
}
function clearLiveDisplay(){
 ["speed","accuracy","latitude","longitude","distance","eta"].forEach(id=>{
  document.getElementById(id).textContent="--";
 });
 currentSpeedKmh=null;
 currentDistanceKm=null;
 document.getElementById("updated").textContent="Waiting for fresh GPS data in the new session.";
 if(marker){map.removeLayer(marker);marker=null;}
 if(trail){map.removeLayer(trail);trail=null;}
 if(accuracyCircle){map.removeLayer(accuracyCircle);accuracyCircle=null;}
}
function escapeHtml(value){
 return String(value).replace(/[&<>"']/g,ch=>({
  "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"
 }[ch]));
}
function renderHistory(items){
 const body=document.getElementById("historyRows");
 if(!items||!items.length){
  body.innerHTML='<tr><td colspan="7" class="empty">No GPS history available yet.</td></tr>';
  return;
 }
 body.innerHTML=items.map((p,index)=>'<tr>'+
  '<td>'+(index+1)+'</td>'+
  '<td>'+escapeHtml(p.email||"Unknown user")+'</td>'+
  '<td>'+new Date(p.recorded_at).toLocaleString()+'</td>'+
  '<td>'+Number(p.latitude).toFixed(6)+'</td>'+
  '<td>'+Number(p.longitude).toFixed(6)+'</td>'+
  '<td>'+(p.accuracy==null?'--':Number(p.accuracy).toFixed(1)+' m')+'</td>'+
  '<td>'+(p.speed==null?'--':(Number(p.speed)*3.6).toFixed(1)+' km/h')+'</td>'+
 '</tr>').join('');
}
async function loadHistory(){
 const historyStatus=document.getElementById("historyStatus");
 historyStatus.textContent="Loading device history...";
 if(!dashboardKey){
  historyStatus.textContent="Not connected. Enter the dashboard access key and click CONNECT first.";
  setStatus("Device history is locked. Connect with your dashboard access key first.");
  document.getElementById("history").scrollIntoView({behavior:"smooth",block:"start"});
  return;
 }
 setStatus("Loading the last 10 GPS records...");
 try{
  const response=await fetch("/api/history",{
   headers:{"X-Dashboard-Key":dashboardKey},cache:"no-store"
  });
  const result=await response.json();
  if(!response.ok)throw new Error(result.error||("HTTP "+response.status));
  renderHistory(result.history||[]);
  historyStatus.textContent=result.history&&result.history.length
   ? "Showing "+result.history.length+" most recent GPS records, including previous sessions."
   : "No GPS records found for this device yet. Start GPS tracking on the phone first.";
  setStatus("Device history loaded successfully.");
  document.getElementById("history").scrollIntoView({behavior:"smooth",block:"start"});
 }catch(e){
  historyStatus.textContent="History error: "+e.message;
  setStatus("Device history failed: "+e.message);
  document.getElementById("history").scrollIntoView({behavior:"smooth",block:"start"});
 }
}
async function resetLocation(){
 if(!dashboardKey){setStatus("Connect with your dashboard key first.");return;}
 if(!confirm("Start a new GPS tracking session? Previous location history will be preserved."))return;
 try{
  const response=await fetch("/api/reset-session",{
   method:"POST",
   headers:{"X-Dashboard-Key":dashboardKey,"Content-Type":"application/json"},
   body:"{}"
  });
  const result=await response.json();
  if(!response.ok)throw new Error(result.error||"Could not reset session");
  clearLiveDisplay();
  setStatus("New tracking session started. Start or continue GPS tracking on the phone.");
  await loadHistory();
  if(timer){clearInterval(timer);timer=setInterval(refresh,2000);}
 }catch(e){
  setStatus("Reset error: "+e.message);
 }
}
async function refresh(){
 try{
  const response=await fetch("/api/latest",{
   headers:{"X-Dashboard-Key":dashboardKey},
   cache:"no-store"
  });
  const result=await response.json();
  if(!response.ok)throw new Error(result.error||"Dashboard request failed");
  if(!result.latest){
   clearLiveDisplay();
   setStatus("Connected. Waiting for GPS data in the current session.");
   renderHistory(result.history||[]);
   return;
  }
  const p=result.latest;
  const point=[p.latitude,p.longitude];
  currentSpeedKmh=p.speed==null?null:p.speed*3.6;
  document.getElementById("speed").textContent=
   (currentSpeedKmh===null?"--":currentSpeedKmh.toFixed(1)+" km/h");
  updateArrivalEstimate();
  document.getElementById("accuracy").textContent=
   (p.accuracy==null?"--":p.accuracy.toFixed(1)+" m");
  document.getElementById("latitude").textContent=p.latitude.toFixed(6);
  document.getElementById("longitude").textContent=p.longitude.toFixed(6);
  document.getElementById("updated").textContent=
   "Last GPS update: "+new Date(p.recorded_at).toLocaleString()+
   " | Email: "+p.email;
  if(!marker){
   marker=L.marker(point).addTo(map).bindPopup("SHUTTLELYZE LIVE SHUTTLE");
   map.setView(point,17);
  }else{
   marker.setLatLng(point);
  }
  if(trail)map.removeLayer(trail);
  if(accuracyCircle)map.removeLayer(accuracyCircle);
  const points=result.trail.map(x=>[x.latitude,x.longitude]);
  if(points.length>1){
   trail=L.polyline(points,{color:"#00bfff",weight:5,opacity:.85}).addTo(map);
  }
  accuracyCircle=L.circle(point,{
   radius:Math.max(p.accuracy||0,3),
   color:"#00bfff",fillOpacity:.12
  }).addTo(map);
  refreshSelectedRouteIfNeeded(point);
  setStatus("Connected. Live GPS data is updating.");
  renderHistory(result.history||[]);
 }catch(e){
  setStatus("Dashboard error: "+e.message);
 }
}
async function connect(){
 const enteredKey=document.getElementById("key").value.trim();
 if(!enteredKey){setStatus("Enter the dashboard access key, then click CONNECT.");return;}
 dashboardKey=enteredKey;
 setStatus("Checking dashboard access...");
 try{
  const response=await fetch("/api/latest",{
   headers:{"X-Dashboard-Key":dashboardKey},cache:"no-store"
  });
  const result=await response.json();
  if(!response.ok)throw new Error(result.error||("HTTP "+response.status));
  if(timer)clearInterval(timer);
  setupMap();
  setStatus("Connected successfully. Loading GPS data and device history...");
  renderHistory(result.history||[]);
  document.getElementById("historyStatus").textContent=
   result.history&&result.history.length
    ? "Showing "+result.history.length+" most recent GPS records."
    : "No GPS records found yet. Start GPS tracking on the phone.";
  await refresh();
  await loadHistory();
  timer=setInterval(refresh,2000);
 }catch(e){
  dashboardKey="";
  if(timer){clearInterval(timer);timer=null;}
  setStatus("Connection failed: "+e.message+" Check the access key and try again.");
 }
}
</script>
</body>
</html>
"""


class GPSHandler(BaseHTTPRequestHandler):

    def send_json(self, status_code, data):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Dashboard-Key")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Dashboard-Key")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Max-Age", "600")
        self.end_headers()

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 12000:
            raise ValueError("Invalid request size.")
        data = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Invalid request.")
        return data

    def authorized_device(self):
        header = self.headers.get("Authorization", "")
        token = header[7:].strip() if header.startswith("Bearer ") else ""
        if not token:
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        with db() as conn:
            row = conn.execute("""
                SELECT email FROM gps_device_tokens
                WHERE token_hash=%s AND expires_at>%s
            """, (digest, time.time())).fetchone()
        return row[0] if row else None

    def authorized_dashboard(self):
        supplied = self.headers.get("X-Dashboard-Key", "")
        return bool(supplied) and hmac.compare_digest(
            supplied, DASHBOARD_READ_KEY
        )

    def do_GET(self):
        path = urlparse(self.path).path

        if path == "/assets/lpu-building.png":
            image_path = os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                "assets",
                "lpu-building.png"
            )
            try:
                with open(image_path, "rb") as image_file:
                    image_data = image_file.read()
            except FileNotFoundError:
                self.send_error(404, "Building image not found")
                return

            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(image_data)))
            self.send_header("Cache-Control", "public, max-age=3600")
            self.end_headers()
            self.wfile.write(image_data)
            return

        if path == "/phone":
            body = PHONE_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/dashboard":
            body = DASHBOARD_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/health":
            self.send_json(200, {"status": "SHUTTLELYZE cloud GPS online"})
            return

        if path == "/api/latest":
            if not self.authorized_dashboard():
                self.send_json(401, {"error": "Dashboard access key is invalid."})
                return

            try:
                with db() as conn:
                    device = conn.execute("""
                        SELECT email FROM gps_locations
                        ORDER BY id DESC LIMIT 1
                    """).fetchone()
                    if not device:
                        self.send_json(200, {"latest": None, "trail": [], "history": []})
                        return

                    email = device[0]
                    session = conn.execute("""
                        SELECT session_id FROM gps_device_sessions
                        WHERE email=%s AND ended_at IS NULL
                        ORDER BY started_at DESC LIMIT 1
                    """, (email,)).fetchone()
                    session_id = session[0] if session else None

                    latest = conn.execute("""
                        SELECT email,latitude,longitude,accuracy,speed,
                               heading,recorded_at
                        FROM gps_locations
                        WHERE email=%s AND session_id=%s
                        ORDER BY id DESC LIMIT 1
                    """, (email, session_id)).fetchone() if session_id else None

                    trail = conn.execute("""
                        SELECT latitude,longitude
                        FROM (
                            SELECT id,latitude,longitude
                            FROM gps_locations
                            WHERE email=%s AND session_id=%s
                            ORDER BY id DESC LIMIT 100
                        ) recent
                        ORDER BY id ASC
                    """, (email, session_id)).fetchall() if session_id else []

                    history = conn.execute("""
                        SELECT email,latitude,longitude,accuracy,speed,recorded_at
                        FROM gps_locations
                        ORDER BY id DESC LIMIT 100
                    """).fetchall()

                item = None
                if latest:
                    item = {
                        "email": latest[0],
                        "latitude": latest[1],
                        "longitude": latest[2],
                        "accuracy": latest[3],
                        "speed": latest[4],
                        "heading": latest[5],
                        "recorded_at": latest[6].isoformat()
                    }
                points = [
                    {"latitude": row[0], "longitude": row[1]}
                    for row in trail
                ]
                history_items = [
                    {
                        "email": row[0],
                        "latitude": row[1],
                        "longitude": row[2],
                        "accuracy": row[3],
                        "speed": row[4],
                        "recorded_at": row[5].isoformat()
                    }
                    for row in history
                ]
                self.send_json(200, {
                    "latest": item, "trail": points, "history": history_items
                })
            except Exception:
                print("[GPS] Could not read latest location.")
                self.send_json(500, {"error": "Could not read GPS data."})
            return

        if path == "/api/history":
            if not self.authorized_dashboard():
                self.send_json(401, {"error": "Dashboard access key is invalid."})
                return
            try:
                with db() as conn:
                    rows = conn.execute("""
                        SELECT email,latitude,longitude,accuracy,speed,recorded_at
                        FROM gps_locations
                        ORDER BY id DESC LIMIT 100
                    """).fetchall()
                history = [
                    {
                        "email": row[0], "latitude": row[1], "longitude": row[2],
                        "accuracy": row[3], "speed": row[4],
                        "recorded_at": row[5].isoformat()
                    }
                    for row in rows
                ]
                self.send_json(200, {"history": history})
            except Exception:
                print("[GPS] Could not read device history.")
                self.send_json(500, {"error": "Could not read device history."})
            return

        self.send_json(404, {"error": "Not found."})

    def do_POST(self):
        path = urlparse(self.path).path

        try:
            if path == "/api/reset-session":
                if not self.authorized_dashboard():
                    self.send_json(401, {"error": "Dashboard access key is invalid."})
                    return
                now = datetime.now(timezone.utc)
                with db() as conn:
                    device = conn.execute("""
                        SELECT email FROM gps_locations
                        ORDER BY id DESC LIMIT 1
                    """).fetchone()
                    if not device:
                        self.send_json(409, {
                            "error": "No verified device has sent GPS data yet."
                        })
                        return
                    email = device[0]
                    conn.execute("""
                        UPDATE gps_device_sessions
                        SET ended_at=%s
                        WHERE email=%s AND ended_at IS NULL
                    """, (now, email))
                    session_id = secrets.token_hex(16)
                    conn.execute("""
                        INSERT INTO gps_device_sessions
                        (session_id,email,started_at,ended_at)
                        VALUES(%s,%s,%s,NULL)
                    """, (session_id, email, now))
                self.send_json(200, {
                    "success": True,
                    "message": "New tracking session started.",
                    "session_started_at": now.isoformat()
                })
                return

            if path == "/api/app/request-otp":
                data = self.read_json()
                email = str(data.get("email", "")).strip().lower()

                if len(email) > 254 or not re.fullmatch(
                    r"[^@\s]+@[^@\s]+\.[^@\s]+", email
                ):
                    self.send_json(400, {"error": "Enter a valid email address."})
                    return

                now = time.time()
                with db() as conn:
                    old = conn.execute("""
                        SELECT sent_at FROM gps_app_otp_challenges WHERE email=%s
                    """, (email,)).fetchone()

                if old and now - old[0] < RESEND_SECONDS:
                    self.send_json(429, {
                        "error": "Please wait before requesting another application OTP."
                    })
                    return

                otp = f"{secrets.randbelow(1000000):06d}"
                salt = secrets.token_hex(16)
                digest = hashlib.sha256(
                    f"{email}:{otp}:{salt}".encode()
                ).hexdigest()

                send_otp(email, otp)

                with db() as conn:
                    conn.execute("""
                        INSERT INTO gps_app_otp_challenges
                        (email,otp_hash,salt,expires_at,sent_at,attempts)
                        VALUES(%s,%s,%s,%s,%s,0)
                        ON CONFLICT(email) DO UPDATE SET
                        otp_hash=EXCLUDED.otp_hash,
                        salt=EXCLUDED.salt,
                        expires_at=EXCLUDED.expires_at,
                        sent_at=EXCLUDED.sent_at,
                        attempts=0
                    """, (email, digest, salt, now + OTP_SECONDS, now))

                self.send_json(200, {"success": True})
                return

            if path == "/api/app/verify-otp":
                data = self.read_json()
                email = str(data.get("email", "")).strip().lower()
                otp = str(data.get("otp", "")).strip()

                if (
                    not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)
                    or not otp.isdigit() or len(otp) != 6
                ):
                    self.send_json(400, {
                        "error": "Enter a valid email and six-digit OTP."
                    })
                    return

                now = time.time()
                with db() as conn:
                    row = conn.execute("""
                        SELECT otp_hash,salt,expires_at,attempts
                        FROM gps_app_otp_challenges WHERE email=%s
                    """, (email,)).fetchone()

                    if not row:
                        self.send_json(400, {
                            "error": "Request a new application OTP first."
                        })
                        return

                    expected, salt, expires, attempts = row

                    if now > expires:
                        conn.execute("""
                            DELETE FROM gps_app_otp_challenges WHERE email=%s
                        """, (email,))
                        self.send_json(400, {
                            "error": "Application OTP expired. Request another."
                        })
                        return

                    if attempts >= MAX_ATTEMPTS:
                        conn.execute("""
                            DELETE FROM gps_app_otp_challenges WHERE email=%s
                        """, (email,))
                        self.send_json(429, {
                            "error": "Too many attempts. Request a new application OTP."
                        })
                        return

                    supplied = hashlib.sha256(
                        f"{email}:{otp}:{salt}".encode()
                    ).hexdigest()

                    if not hmac.compare_digest(supplied, expected):
                        conn.execute("""
                            UPDATE gps_app_otp_challenges
                            SET attempts=attempts+1 WHERE email=%s
                        """, (email,))
                        self.send_json(400, {"error": "Incorrect application OTP."})
                        return

                    conn.execute("""
                        DELETE FROM gps_app_otp_challenges WHERE email=%s
                    """, (email,))

                self.send_json(200, {"success": True})
                return

            if path == "/api/request-otp":
                data = self.read_json()
                email = str(data.get("email", "")).strip().lower()

                if len(email) > 254 or not re.fullmatch(
                    r"[^@\s]+@[^@\s]+\.[^@\s]+", email
                ):
                    self.send_json(400, {"error": "Enter a valid email address."})
                    return

                now = time.time()
                with db() as conn:
                    old = conn.execute("""
                        SELECT sent_at FROM gps_otp_challenges WHERE email=%s
                    """, (email,)).fetchone()

                if old and now - old[0] < RESEND_SECONDS:
                    self.send_json(429, {
                        "error": "Please wait before requesting another OTP."
                    })
                    return

                otp = f"{secrets.randbelow(1000000):06d}"
                salt = secrets.token_hex(16)
                digest = hashlib.sha256(
                    f"{email}:{otp}:{salt}".encode()
                ).hexdigest()

                send_otp(email, otp)

                with db() as conn:
                    conn.execute("""
                        INSERT INTO gps_otp_challenges
                        (email,otp_hash,salt,expires_at,sent_at,attempts)
                        VALUES(%s,%s,%s,%s,%s,0)
                        ON CONFLICT(email) DO UPDATE SET
                        otp_hash=EXCLUDED.otp_hash,
                        salt=EXCLUDED.salt,
                        expires_at=EXCLUDED.expires_at,
                        sent_at=EXCLUDED.sent_at,
                        attempts=0
                    """, (email, digest, salt, now + OTP_SECONDS, now))

                self.send_json(200, {"success": True})
                return

            if path == "/api/verify-otp":
                data = self.read_json()
                email = str(data.get("email", "")).strip().lower()
                otp = str(data.get("otp", "")).strip()

                if not email or not otp.isdigit() or len(otp) != 6:
                    self.send_json(400, {
                        "error": "Enter your email and six-digit OTP."
                    })
                    return

                now = time.time()
                with db() as conn:
                    row = conn.execute("""
                        SELECT otp_hash,salt,expires_at,attempts
                        FROM gps_otp_challenges WHERE email=%s
                    """, (email,)).fetchone()

                    if not row:
                        self.send_json(400, {
                            "error": "Request a new OTP first."
                        })
                        return

                    expected, salt, expires, attempts = row

                    if now > expires:
                        conn.execute("""
                            DELETE FROM gps_otp_challenges WHERE email=%s
                        """, (email,))
                        self.send_json(400, {
                            "error": "OTP expired. Request another."
                        })
                        return

                    if attempts >= MAX_ATTEMPTS:
                        conn.execute("""
                            DELETE FROM gps_otp_challenges WHERE email=%s
                        """, (email,))
                        self.send_json(429, {
                            "error": "Too many attempts. Request a new OTP."
                        })
                        return

                    supplied = hashlib.sha256(
                        f"{email}:{otp}:{salt}".encode()
                    ).hexdigest()

                    if not hmac.compare_digest(supplied, expected):
                        conn.execute("""
                            UPDATE gps_otp_challenges
                            SET attempts=attempts+1 WHERE email=%s
                        """, (email,))
                        self.send_json(400, {"error": "Incorrect OTP."})
                        return

                    conn.execute("""
                        DELETE FROM gps_otp_challenges WHERE email=%s
                    """, (email,))

                    token = secrets.token_urlsafe(32)
                    token_hash = hashlib.sha256(token.encode()).hexdigest()

                    conn.execute("""
                        INSERT INTO gps_device_tokens
                        (token_hash,email,expires_at,created_at)
                        VALUES(%s,%s,%s,%s)
                    """, (
                        token_hash, email,
                        now + TOKEN_HOURS * 3600, now
                    ))

                self.send_json(200, {
                    "success": True,
                    "token": token,
                    "expires_in_seconds": TOKEN_HOURS * 3600
                })
                return

            if path == "/api/location":
                email = self.authorized_device()
                if not email:
                    self.send_json(401, {
                        "error": "Verify your email again."
                    })
                    return

                data = self.read_json()
                lat = float(data["latitude"])
                lon = float(data["longitude"])

                if not (
                    math.isfinite(lat) and math.isfinite(lon)
                    and -90 <= lat <= 90 and -180 <= lon <= 180
                ):
                    raise ValueError("Invalid GPS coordinates.")

                def optional_number(key, minimum, maximum):
                    value = data.get(key)
                    if value is None:
                        return None
                    number = float(value)
                    if not math.isfinite(number) or not minimum <= number <= maximum:
                        raise ValueError("Invalid " + key)
                    return number

                accuracy = optional_number("accuracy", 0, 100000)
                speed = optional_number("speed", 0, 1000)
                heading = optional_number("heading", 0, 360)

                with db() as conn:
                    active = conn.execute("""
                        SELECT session_id FROM gps_device_sessions
                        WHERE email=%s AND ended_at IS NULL
                        ORDER BY started_at DESC LIMIT 1
                    """, (email,)).fetchone()
                    session_id = active[0] if active else secrets.token_hex(16)
                    if not active:
                        conn.execute("""
                            INSERT INTO gps_device_sessions
                            (session_id,email,started_at,ended_at)
                            VALUES(%s,%s,%s,NULL)
                        """, (session_id, email, datetime.now(timezone.utc)))
                    conn.execute("""
                        INSERT INTO gps_locations
                        (email,latitude,longitude,accuracy,speed,heading,recorded_at,session_id)
                        VALUES(%s,%s,%s,%s,%s,%s,%s,%s)
                    """, (
                        email, lat, lon, accuracy, speed, heading,
                        datetime.now(timezone.utc), session_id
                    ))

                self.send_json(200, {"success": True})
                return

            self.send_json(404, {"error": "Not found."})

        except (ValueError, KeyError, json.JSONDecodeError,
                UnicodeDecodeError) as error:
            self.send_json(400, {"error": str(error) or "Invalid request data."})
        except RuntimeError as error:
            self.send_json(502, {"error": str(error)})
        except Exception:
            print("[GPS] Unexpected server error.")
            self.send_json(500, {"error": "Server error."})

    def log_message(self, fmt, *args):
        print("[GPS CLOUD] " + (fmt % args))


if __name__ == "__main__":
    check_config()
    init_db()
    print("SHUTTLELYZE cloud GPS server starting...")
    print(f"Listening on port {PORT}")
    server = ThreadingHTTPServer((HOST, PORT), GPSHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping SHUTTLELYZE cloud GPS server...")
    finally:
        server.server_close()
