"""Short-lived LAN transport. No library, file access or device configuration endpoints."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
import json
from pathlib import Path
from queue import Queue, Empty, Full
import secrets
import shutil
import ssl
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import time

from .i18n import _


PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Count-In Live</title><style>
body{max-width:600px;margin:6vh auto;padding:15px;background:#131c26;color:#eee;font:18px system-ui;text-align:center}
button,input{border:0;border-radius:14px;background:#253747;color:#fff;font-size:20px;padding:18px 13px;margin:4px}
button{min-width:28%}button:first-of-type,#play{background:#116fbc}#stop{background:#bd3048}
input{width:80%}h1{font-size:38px}#time{font-size:36px;font-variant-numeric:tabular-nums}small{color:#93bdd7}</style>
<small>COUNT-IN · LIVE</small><h1 id=title>Remote</h1>
<div id=pair><input type=password placeholder="Session code" autocomplete=off id=code><button id=join>Connect</button></div>
<div hidden id=pad><p id=time></p><button data-id=prev>⏮</button><button id=play data-id=play>▶ Play</button>
<button data-id=next>⏭</button><br><button data-id=slower>− 1%</button><button data-id=loop>↻ Loop</button>
<button data-id=faster>+ 1%</button><p><button id=stop data-id=stop>■ Stop</button></p></div>
<p id=info></p><script>
const el=id=>document.getElementById(id);
let key='';
async function send(cmd){
 try{let r=await fetch('/'+cmd,{method:'POST',headers:{'X-Count-In':key},cache:'no-store'});
 if(!r.ok)throw Error(r.status);
 let data=await r.json();
 el('title').textContent=data.title;el('time').textContent=data.time;el('info').textContent=data.status;
 el('pad').hidden=false;el('pair').hidden=true;
 }catch(e){el('info').textContent='Disconnected';el('pair').hidden=false;el('pad').hidden=true;key='';}
}
el('join').onclick=()=>{key=el('code').value.trim();el('code').value='';send('state')};
document.querySelectorAll('[data-id]').forEach(b=>b.onclick=()=>send(b.dataset.id));
setInterval(()=>{if(key)send('state')},750)</script>""".encode()

COMMANDS = ("prev","next","play","stop","loop","slower","faster")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, data=b"", mime="application/json"):
        self.send_response(status)
        self.send_header("Content-Type",mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Frame-Options","DENY")
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("Content-Security-Policy","default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/":
            self.reply(200,PAGE,"text/html; charset=utf-8")
        else:
            self.reply(404)

    def do_POST(self):
        s = self.server
        if (self.headers.get("Host") != s.location or self.headers.get("Origin",s.url)!=s.url
                or not secrets.compare_digest(self.headers.get("X-Count-In","").encode(),s.code.encode())):
            self.reply(403)
            return
        if self.path != "/state":
            if self.path not in {"/"+cmd for cmd in COMMANDS}:
                self.reply(404)
                return
            try:
                s.actions.put_nowait((time.monotonic(),self.path[1:]))
            except Full:
                self.reply(429)
                return
        self.reply(200,s.state)


class Session(ThreadingHTTPServer):
    allow_reuse_address = False

    def __init__(self, host):
        addr = ip_address(host)
        if addr.version != 4 or not addr.is_private or addr.is_unspecified or addr.is_link_local:
            raise ValueError("Private IPv4 required")
        self.code = secrets.token_hex(8)
        self.actions = Queue(8)
        self.state = b"{}"
        self.context = None
        self.fingerprint = ""
        if not addr.is_loopback:
            self.context, self.fingerprint = certificate(host)
        super().__init__((host,0), Handler)
        self.location = f"{host}:{self.server_port}"
        self.url = ("https://" if self.context else "http://")+self.location
        self.worker = Thread(target=self.serve_forever,args=(.1,),daemon=True)
        self.worker.start()

    def get_request(self):
        sock, peer = super().get_request()
        sock.settimeout(3)
        return sock, peer

    def finish_request(self, request, client_address):
        if self.context:
            with self.context.wrap_socket(request, server_side=True) as tls:
                super().finish_request(tls,client_address)
        else:
            super().finish_request(request,client_address)

    def close(self):
        self.shutdown()
        self.server_close()
        self.worker.join()


def certificate(host):
    import hashlib
    exe = "/usr/bin/openssl" if Path("/usr/bin/openssl").is_file() else shutil.which("openssl")
    if not exe:
        raise OSError("LAN · OpenSSL required")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with TemporaryDirectory() as folder:
        root = Path(folder)
        (root/"config").write_text(f"""[req]
distinguished_name=dn
prompt=no
x509_extensions=ext
[dn]
CN={host}
[ext]
subjectAltName=IP:{host}
""","ascii")
        subprocess.run([exe,"req","-x509","-nodes","-newkey","rsa:2048","-sha256","-days","1",
                        "-config","config","-keyout","key.pem","-out","cert.pem"], cwd=folder,
                       timeout=12, check=True, stdin=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        context.load_cert_chain(root/"cert.pem",root/"key.pem")
        data = ssl.PEM_cert_to_DER_cert((root/"cert.pem").read_text("ascii"))
    return context, hashlib.sha256(data).hexdigest()


def command(w, name):
    from PySide6.QtWidgets import QApplication
    modal = QApplication.activeModalWidget()
    if modal:
        if modal is getattr(w,"live_dialog",None) and name in modal.commands:
            modal.commands[name]()
        return
    if w.job or w._take_mode != "play" or (w.take_panel and w.take_panel.busy()):
        return
    if name == "stop":
        w._stop()
    elif name == "play":
        if w.current and w.play_start is None and not w.want_play:
            w._play_song()
    elif name in COMMANDS:
        w.controls.trigger(name)


def open_panel(w):
    from PySide6.QtWidgets import QComboBox,QPushButton,QLabel
    from PySide6.QtNetwork import QNetworkInterface
    from PySide6.QtCore import QTimer, Qt
    from .studio import panel, row
    if hasattr(w,"remote_panel"):
        w.remote_panel.show()
        w.remote_panel.raise_()
        return
    d, layout = panel(w, _("Пульт телефона"), 560)
    w.remote_panel = d
    d.finished.disconnect(d.deleteLater)
    addresses = QComboBox()
    addresses.addItem("Local · 127.0.0.1","127.0.0.1")
    for ip in QNetworkInterface.allAddresses():
        if not ip.toIPv4Address() or ":" in ip.toString():
            continue
        addr = ip_address(ip.toString())
        if addr.is_private and not (addr.is_loopback or addr.is_link_local or addr.is_unspecified):
            addresses.addItem("LAN · "+str(addr),str(addr))
    layout.addWidget(addresses)
    status = QLabel(wordWrap=True, textFormat=Qt.PlainText, textInteractionFlags=Qt.TextSelectableByMouse)
    layout.addWidget(status)
    start = QPushButton(_("Включить пульт"))
    stop = QPushButton(_("Отключить пульт"))
    row(layout,start,stop)
    layout.addWidget(QLabel(_("В общей сети сверяйте отпечаток сертификата. Код даёт управление воспроизведением. Закройте окно, чтобы завершить сеанс."),wordWrap=True))
    timer = QTimer(d,interval=100)
    server = None
    def disable():
        nonlocal server
        timer.stop()
        if server:
            server.close()
            server = None
        start.setEnabled(True)
        stop.setEnabled(False)
        addresses.setEnabled(True)
        status.clear()

    def enable():
        nonlocal server
        try:
            server = Session(addresses.currentData())
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            status.setText(str(exc))
            return
        start.setEnabled(False)
        stop.setEnabled(True)
        addresses.setEnabled(False)
        status.setText(f"{server.url}\n{server.code}\n{server.fingerprint}")
        timer.start()

    def poll():
        if server is None:
            return
        try:
            at, name = server.actions.get_nowait()
            if time.monotonic()-at < 1:
                command(w,name)
        except Empty:
            pass
        live = getattr(w,"live_dialog",None)
        title = live.live_title.text() if live else w.title.text()
        server.state = json.dumps(dict(title=title, time="" if live else w.lcd_time.text(),
                                       status="Live" if live else f"{w.speed}% · {w.lcd_bar.text()}")).encode()

    timer.timeout.connect(poll)
    start.clicked.connect(enable)
    stop.clicked.connect(disable)
    d.finished.connect(disable)
    w.destroyed.connect(lambda: server.close() if server else None)
    d.shutdown = disable
    disable()
    d.show()
