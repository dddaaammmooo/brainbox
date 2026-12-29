"""Live browser page that shows all 60 inputs of a Compumedics Grael.

Run it from the repository and open the address it prints::

    python examples/grael_monitor.py                         # finds the unit by its beacon
    python examples/grael_monitor.py 10.1.2.3 0xC0FFEE    # or name it

Only this computer can open the page. The amplifier streams only while the page is open. The page is a
viewer for trying out signals; it is not a medical device.
"""

import argparse
import base64
import json
import queue
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
from scipy import signal

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from acquisition.compumedics.grael import GraelDevice, scan  # noqa: E402
from acquisition.compumedics.grael.constants import CHANNELS, CONTROL_PORT, STREAM_PORT  # noqa: E402

RATE = 256
BLOCK = 16
EMG = (28, 29, 30, 33, 34)
RESPIRATORY = (48, 49, 50, 51, 52, 53, 54)
MIC = 55
OXIMETRY = (56, 57, 58, 59)


class FilterBank:
    """Causal display filters, one design per kind of input. Oximetry passes unchanged."""

    def __init__(self, mains):
        """Design the filters for a mains frequency of 50 or 60 Hz."""
        def band(low, high):
            """Band-pass with notches at the mains frequency and its first harmonic."""
            parts = [signal.butter(2, low, "high", fs=RATE, output="sos"),
                     signal.butter(8, high, fs=RATE, output="sos")]
            for freq, q in ((mains, 8), (mains, 20), (2 * mains, 20)):
                parts.append(signal.tf2sos(*signal.iirnotch(freq, q, RATE)))
            return np.vstack(parts)

        special = EMG + RESPIRATORY + (MIC,) + OXIMETRY
        eeg = tuple(c.id for c in CHANNELS if c.id not in special)
        self._groups = [
            (list(eeg), band(0.5, 35)),
            (list(EMG), band(10, 90)),
            (list(RESPIRATORY), signal.butter(4, 10, fs=RATE, output="sos")),
            ([MIC], signal.butter(2, 10, "high", fs=RATE, output="sos")),
        ]
        self._state = [None] * len(self._groups)

    def process(self, x):
        """Filter the next block, an array of samples by channels."""
        y = np.array(x, dtype=float)
        for i, (ids, sos) in enumerate(self._groups):
            if self._state[i] is None:
                self._state[i] = signal.sosfilt_zi(sos)[:, :, None] * x[0, ids]
            y[:, ids], self._state[i] = signal.sosfilt(sos, x[:, ids], axis=0, zi=self._state[i])
        return y


def hum_amplitude(x, mains):
    """Return the amplitude of the mains hum of each channel in one second of samples."""
    wave = np.exp(-2j * np.pi * mains * np.arange(len(x)) / RATE)
    return 2 * np.abs(wave @ (x - x.mean(axis=0))) / len(x)


class Reader(threading.Thread):
    """Reads the amplifier while at least one page is open, and passes the blocks on."""

    def __init__(self, address, device_id, mains, control_port=CONTROL_PORT, stream_port=STREAM_PORT):
        """Remember how to reach the amplifier; :meth:`start` begins the work."""
        super().__init__(daemon=True)
        self._target = (address, device_id, control_port, stream_port)
        self._mains = mains
        self._lock = threading.Lock()
        self._clients = set()
        self._wake = threading.Event()
        self._done = threading.Event()
        self._last_state = {"state": "Connecting", "name": ""}

    def subscribe(self):
        """Register a page and return the queue that receives its messages."""
        q = queue.Queue(maxsize=200)
        with self._lock:
            q.put(self._last_state)
            self._clients.add(q)
        self._wake.set()
        return q

    def unsubscribe(self, q):
        """Forget a page that was closed."""
        with self._lock:
            self._clients.discard(q)

    def stop(self):
        """End the thread and release the amplifier."""
        self._done.set()
        self._wake.set()
        self.join(timeout=10)

    def _publish(self, message):
        """Send a message to every page; a page that does not keep up misses blocks."""
        with self._lock:
            if "state" in message:
                self._last_state = message
            for q in self._clients:
                try:
                    q.put_nowait(message)
                except queue.Full:
                    pass

    def run(self):
        """Stream whenever a page is open, and reconnect after errors."""
        while not self._done.is_set():
            if not self._clients:
                self._wake.wait()
                self._wake.clear()
                continue
            try:
                self._stream()
            except Exception as exc:
                self._publish({"state": f"Reconnecting ({type(exc).__name__})", "name": ""})
                self._done.wait(2)

    def _stream(self):
        """Pass on blocks until the last page is closed or the connection ends."""
        with GraelDevice(*self._target) as dev:
            status = dev.status()
            if status.mode != "idle":
                raise ConnectionError("the amplifier is streaming to another program")
            client = dev.start(RATE)
            self._publish({"state": "Live", "name": status.name})
            bank, recent, rows = FilterBank(self._mains), np.zeros((0, len(CHANNELS))), []
            for frame in client.frames():
                if self._done.is_set() or not self._clients:
                    return
                rows.append(frame.floats + frame.ints)
                if len(rows) < BLOCK:
                    continue
                x, rows = np.array(rows, dtype=float), []
                recent = np.vstack([recent, x])[-RATE:]
                self._publish({
                    "raw": _encode(x),
                    "filtered": _encode(bank.process(x)),
                    "hum": [float(f"{v:.3g}") for v in hum_amplitude(recent, self._mains)],
                    "lost": client.frames_missing,
                })
        raise ConnectionError("the stream ended")


def _encode(x):
    """Pack samples as base64 text of little-endian float32 values."""
    return base64.b64encode(np.asarray(x, dtype="<f4").tobytes()).decode()


def make_server(reader, port):
    """Create the web server for the page, reachable from this computer only."""
    info = [{"id": c.id, "name": c.name, "unit": c.unit, "kind": c.kind} for c in CHANNELS]
    page = PAGE.replace("__CHANNELS__", json.dumps(info)).replace("__RATE__", str(RATE)).encode()

    class Handler(BaseHTTPRequestHandler):
        """Serves the page and its stream of events."""

        def log_message(self, *args):
            """Keep the terminal quiet."""

        def do_GET(self):
            """Answer a request; other host names are refused, so other web sites cannot read the data."""
            if self.headers.get("Host", "").rsplit(":", 1)[0] not in ("127.0.0.1", "localhost"):
                self.send_error(403)
            elif self.path == "/":
                self._start("text/html; charset=utf-8", len(page))
                self.wfile.write(page)
            elif self.path == "/events":
                self._events()
            else:
                self.send_error(404)

        def _start(self, kind, length=None):
            """Send the response headers."""
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Cache-Control", "no-store")
            if length is not None:
                self.send_header("Content-Length", str(length))
            self.end_headers()

        def _events(self):
            """Send messages until the page is closed."""
            self.close_connection = True
            self._start("text/event-stream")
            q = reader.subscribe()
            try:
                while True:
                    try:
                        text = "data: " + json.dumps(q.get(timeout=2)) + "\n\n"
                    except queue.Empty:
                        text = ": still here\n\n"
                    self.wfile.write(text.encode())
                    self.wfile.flush()
            except OSError:
                pass
            finally:
                reader.unsubscribe(q)

    Handler.protocol_version = "HTTP/1.1"
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    return server


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<link rel="icon" href="data:,"><title>Grael live inputs</title>
<style>
:root{color-scheme:light dark;--bg:#f4f3f0;--card:#fcfcfb;--ink:#0b0b0b;--muted:#52514e;--line:#dddbd5;--trace:#2a78d6;--warn:#8a5200}
@media(prefers-color-scheme:dark){:root{--bg:#111110;--card:#1a1a19;--ink:#f5f4f0;--muted:#b3b1aa;--line:#373633;--trace:#5b9df0;--warn:#f0b04a}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:13px/1.35 "Segoe UI",system-ui,sans-serif}
header{position:sticky;top:0;z-index:1;display:flex;flex-wrap:wrap;gap:8px 18px;align-items:center;padding:10px 16px;background:var(--card);border-bottom:1px solid var(--line)}
h1{font-size:16px;margin:0}#state{color:var(--muted);margin-right:auto}#state.bad{color:var(--warn);font-weight:600}
label{color:var(--muted)}select,header button{font:inherit;color:var(--ink);background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:4px 8px}
main{padding:0 12px;--cols:4;--row:62px;--text:13px;font-size:var(--text)}h2{font-size:13px;line-height:18px;margin:0;padding:6px 0 4px}
.grid{display:grid;grid-template-columns:repeat(var(--cols),minmax(0,1fr));grid-auto-rows:var(--row);gap:6px}
.cell{display:flex;flex-direction:column;width:100%;height:100%;overflow:hidden;min-width:0;text-align:left;font:inherit;color:inherit;background:var(--card);border:1px solid var(--line);border-radius:6px;padding:4px 8px;cursor:pointer}
.cell:focus-visible{outline:2px solid var(--trace)}.cell.big{position:fixed;left:12px;right:12px;top:calc(var(--head) + 12px);bottom:12px;width:auto;height:auto;z-index:2;font-size:18px}
.top{display:flex;gap:8px;white-space:nowrap}.top b{font-weight:600}.num{color:var(--muted);min-width:1.4em}
.hum{color:var(--warn)}.scale{margin-left:auto;color:var(--muted);font-variant-numeric:tabular-nums}
canvas{display:block;width:100%;height:0;flex:1 1 0;min-height:0}.tile{cursor:default}.tile strong{margin:auto 0;font-size:calc(var(--text)*1.9);line-height:1.1;font-weight:600}
.nospare .spare{display:none}
</style></head><body>
<header><h1>Grael live inputs</h1><span id="state" role="status">Connecting</span>
<label>Signal <select id="mode"><option value="filtered">Filtered</option><option value="raw">Raw</option></select></label>
<label>Time <select id="secs"><option>5</option><option selected>10</option><option>30</option></select> s</label>
<label>Head scale <select id="fix"><option value="0">Auto</option><option value="50">±50 µV</option><option value="100">±100 µV</option><option value="200">±200 µV</option><option value="1000">±1 mV</option></select></label>
<label><input type="checkbox" id="spare" checked> Spare inputs</label>
<button id="pause">Pause</button></header><main></main>
<script>
const CH=__CHANNELS__,RATE=__RATE__,N=60,CAP=RATE*31,$=i=>document.getElementById(i),main=document.querySelector('main');
const buf={raw:new Float32Array(N*CAP),filtered:new Float32Array(N*CAP)};
let total=0,frozen=null,snap=null,last=0,lost=0,state='Connecting',unit='',hum=[],dirty=true;
const groups=[['Head (EEG, eyes, chin)',c=>c.id<32],['Bipolar (ECG, legs)',c=>c.id>=32&&c.id<48],['Breathing, sensors and oximeter',c=>c.id>=48]];
const cells=[];
for(const [title,test] of groups){
  const h=document.createElement('h2');h.textContent=title;const g=document.createElement('div');g.className='grid';main.append(h,g);
  for(const c of CH.filter(test)){
    const tile=c.id>=56&&c.id<59,e=document.createElement(tile?'div':'button');
    e.className='cell'+(tile?' tile':'')+(/^Channel /.test(c.name)?' spare':'');
    e.innerHTML='<span class="top"><span class="num"></span><b></b><span class="hum"></span><span class="scale"></span></span>'+(tile?'<strong>–</strong>':'<canvas></canvas>');
    e.querySelector('.num').textContent=c.id+1;e.querySelector('b').textContent=c.name;g.append(e);
    const o={c,e,tile,hum:e.querySelector('.hum'),scale:e.querySelector('.scale'),big:e.querySelector('strong'),cv:e.querySelector('canvas'),x:null,seen:true};
    if(!tile){e.title='Click to enlarge or shrink; Esc closes';e.onclick=()=>{const on=!e.classList.contains('big');cells.forEach(k=>k.e.classList.remove('big'));e.classList.toggle('big',on);dirty=true};
      o.cv.onmousemove=v=>{o.x=v.offsetX;dirty=true};o.cv.onmouseleave=()=>{o.x=null;dirty=true}}
    cells.push(o);
  }}
const io=new IntersectionObserver(l=>{for(const i of l)cells.find(o=>o.e===i.target).seen=i.isIntersecting;dirty=true});cells.forEach(o=>io.observe(o.e));
const nice=v=>{const p=10**Math.floor(Math.log10(v));for(const k of [1,2,5,10])if(k*p>=v*.9999)return k*p};
function fmt(v,u){const a=Math.abs(v);if(u==='V')return a<.001?(v*1e6).toFixed(a<1e-5?1:0)+' µV':a<1?+(v*1e3).toPrecision(3)+' mV':+v.toPrecision(3)+' V';return +v.toPrecision(3)+(u?' '+u:'')}
const floor=c=>c.id<48?20e-6:c.id===55?1e-4:c.unit==='V'?1e-3:c.id===51?1:c.id===52?.2:.05;
function draw(o,css){
  const cv=o.cv,W=cv.clientWidth,H=cv.clientHeight,d=devicePixelRatio||1;if(!W)return;
  if(cv.width!==Math.round(W*d)||cv.height!==Math.round(H*d)){cv.width=Math.round(W*d);cv.height=Math.round(H*d)}
  const g=cv.getContext('2d');g.setTransform(d,0,0,d,0,0);g.clearRect(0,0,W,H);
  const b=(snap||buf)[$('mode').value],end=frozen??total,span=$('secs').value*RATE,have=Math.min(span,end,CAP-RATE);
  const at=k=>b[o.c.id*CAP+k%CAP];let lo=Infinity,hi=-Infinity;
  for(let k=end-have;k<end;k++){const v=at(k);if(v<lo)lo=v;if(v>hi)hi=v}
  g.strokeStyle=css.line;g.lineWidth=1;g.beginPath();g.moveTo(0,H/2);g.lineTo(W,H/2);g.stroke();
  if(!have){o.scale.textContent='';return}
  const fixed=+$('fix').value&&o.c.id<32,zero=o.c.id<48&&$('mode').value==='filtered',mid=zero?0:(lo+hi)/2;
  const half=fixed?$('fix').value*1e-6:nice(Math.max(floor(o.c),zero?Math.max(-lo,hi):(hi-lo)/2)),y=v=>H/2-Math.max(-1,Math.min(1,(v-mid)/half))*(H/2-2);
  g.strokeStyle=css.trace;g.lineWidth=H>120?1.6:1.1;g.lineJoin='round';g.beginPath();
  let px=-1,a=0,z=0,first=true;const flush=()=>{const x=px+.5;if(first){g.moveTo(x,y(a));first=false}else g.lineTo(x,y(a));if(z!==a)g.lineTo(x,y(z))};
  for(let k=end-have;k<end;k++){const x=Math.floor((k-end+span)/span*W),v=at(k);if(x!==px){if(px>=0)flush();px=x;a=z=v}else{if(v<a)a=v;if(v>z)z=v}}
  flush();g.stroke();
  let text=(zero||fixed?'':fmt(mid,o.c.unit)+' ')+'±'+fmt(half,o.c.unit);
  if(o.x!==null){const k=end-span+Math.floor(o.x/W*span);if(k>=end-have&&k<end){g.strokeStyle=css.muted;g.lineWidth=1;g.beginPath();g.moveTo(o.x,0);g.lineTo(o.x,H);g.stroke();text=((k-end)/RATE).toFixed(1)+' s: '+fmt(at(k),o.c.unit)}}
  o.scale.textContent=text;
}
function tile(o){
  const end=frozen??total;if(!end)return;const v=i=>(snap||buf).raw[i*CAP+(end-1)%CAP],id=o.c.id;let t,n='';
  if(id===56){const s=v(56);if(s>=32512||s===127)t='No reading';else{t=(s>127?s/256:s).toFixed(0)+' %';if(s>127)n='scale not confirmed'}}
  else if(id===57)t=v(57)>=511?'No reading':v(57)+' bpm';
  else t=['Good','Poor','Off'][v(58)]??'Code '+v(58);
  o.big.textContent=t;o.scale.textContent=n;
}
function render(){
  const stale=last&&performance.now()-last>2000,ok=state==='Live'&&!stale;
  $('state').className=ok||state==='Connecting'?'':'bad';
  $('state').textContent=(frozen!==null?'Paused · ':'')+(stale&&state==='Live'?'No new data':state)+(unit?' · '+unit:'')+(last?' · '+lost+' samples lost':'');
  if(!dirty)return;dirty=false;
  const s=getComputedStyle(document.documentElement),css={trace:s.getPropertyValue('--trace'),line:s.getPropertyValue('--line'),muted:s.getPropertyValue('--muted')};
  for(const o of cells){if(!o.seen)continue;if(o.tile){tile(o);continue}
    draw(o,css);const h=hum[o.c.id];o.hum.textContent=o.c.id<48&&h>.001?'⚠ hum '+fmt(h,'V'):''}
}
// Choose the number of columns that fills the window with every input visible and wide traces.
function layout(){
  const head=document.querySelector('header').offsetHeight,spare=$('spare').checked,W=innerWidth-24;
  document.documentElement.style.setProperty('--head',head+'px');
  const counts=groups.map(([,test])=>CH.filter(c=>test(c)&&(spare||!/^Channel /.test(c.name))).length);
  let best=null;
  for(let cols=1;cols<=16;cols++){
    const rows=counts.map(n=>Math.ceil(n/cols)),total=rows.reduce((a,b)=>a+b),gaps=rows.reduce((a,r)=>a+(r-1)*6,0);
    const w=(W-(cols-1)*6)/cols,h=(innerHeight-head-counts.length*28-gaps-8)/total;
    if(w<190)break;
    const fits=h>=54,score=(fits?0:100+54-h)+Math.abs(Math.log(w/h/5));
    if(!best||score<best.score)best={cols,score,h:fits?Math.floor(h):62};
  }
  best??={cols:1,h:62};
  main.style.setProperty('--cols',best.cols);main.style.setProperty('--row',best.h+'px');
  main.style.setProperty('--text',Math.max(13,Math.min(18,best.h/9))+'px');dirty=true;
}
layout();addEventListener('resize',layout);
addEventListener('keydown',e=>{if(e.key==='Escape'){cells.forEach(o=>o.e.classList.remove('big'));dirty=true}});
setInterval(render,60);
const decode=t=>new Float32Array(Uint8Array.from(atob(t),c=>c.charCodeAt(0)).buffer);
new EventSource('/events').onmessage=m=>{const d=JSON.parse(m.data);
  if(d.state){state=d.state;unit=d.name;return}
  for(const k of ['raw','filtered']){const x=decode(d[k]),n=x.length/N;for(let i=0;i<n;i++)for(let c=0;c<N;c++)buf[k][c*CAP+(total+i)%CAP]=x[i*N+c]}
  total+=decode(d.raw).length/N;hum=d.hum;lost=d.lost;last=performance.now();
  if(frozen===null)dirty=true};
$('pause').onclick=()=>{if(frozen===null){frozen=total;snap={raw:buf.raw.slice(),filtered:buf.filtered.slice()}}else frozen=snap=null;$('pause').textContent=frozen===null?'Pause':'Resume';dirty=true};
$('spare').onchange=()=>{document.body.classList.toggle('nospare',!$('spare').checked);layout()};
for(const i of ['mode','secs','fix'])$(i).onchange=()=>dirty=true;
</script></body></html>
"""


def main():
    """Find the amplifier, serve the page, and open it in the browser."""
    p = argparse.ArgumentParser(description="Live view of all Grael inputs")
    p.add_argument("address", nargs="?", help="IP address of the unit; found by its beacon if left out")
    p.add_argument("device_id", nargs="?", type=lambda x: int(x, 0), help="device id, such as 0xC0FFEE")
    p.add_argument("--port", type=int, default=8760)
    p.add_argument("--mains", type=int, choices=(50, 60), default=50, help="mains frequency in Hz")
    p.add_argument("--no-browser", action="store_true", help="only print the address of the page")
    a = p.parse_args()
    if a.address and a.device_id is None:
        p.error("give the device id as well as the address")
    if not a.address:
        print("Looking for a Grael ...")
        found = scan(12)
        if not found:
            sys.exit("No Grael found. Check that it is on and on this network.")
        a.address, a.device_id = found[0].address, found[0].device_id
    reader = Reader(a.address, a.device_id, a.mains)
    server = make_server(reader, a.port)
    reader.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"Showing 0x{a.device_id:08X} at {a.address} on {url}  (Ctrl-C to stop)", flush=True)
    if not a.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        reader.stop()
        server.server_close()


if __name__ == "__main__":
    main()
