import os, re, time, socket, struct, logging, threading
from datetime import datetime, timezone
from urllib.parse import urljoin
import requests
from bs4 import BeautifulSoup
from flask import Flask, render_template, request, jsonify

SVISTA_URL = os.getenv("SVISTA_URL", "https://www.fungoepigeo.eu/svista.html")
DEFAULT_REM_URL = os.getenv("REM_URL", "http://rem.keyhosting.org/copia/0GG11LG10RN0D3LL4V3R1T454321.php")
DEFAULT_RLD_URL = os.getenv("RLD_URL", "http://rld.keyhosting.org/cerco/M1TT1MU4LL4RM3PR1M4D3LT3MP04321.php")
SVISTA_POLL_SECONDS = int(os.getenv("SVISTA_POLL_SECONDS", "300"))

IRC_SERVER = os.getenv("IRC_SERVER", "irc.explosionirc.net")
IRC_PORT = int(os.getenv("IRC_PORT", "6667"))
IRC_CHANNEL = os.getenv("IRC_CHANNEL", "#reloaded")
IRC_NICK = os.getenv("IRC_NICK", "TrueNAS_WebDL")
DOWNLOAD_DIR = "/downloads"

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)
app = Flask(__name__)

downloads_status = {}
status_lock = threading.Lock()

links_lock = threading.Lock()
site_links = {
    "rem": DEFAULT_REM_URL,
    "rld": DEFAULT_RLD_URL,
    "svista_url": SVISTA_URL,
    "last_check": None,
    "last_update": None,
    "last_error": None,
    "last_changed_keys": [],
    "check_count": 0,
}

def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

def extract_url_from_element(el, base_url):
    href = (el.get("href") or "").strip()
    if href and not href.startswith("#") and not href.lower().startswith("javascript:"):
        return urljoin(base_url, href)
    onclick = str(el.get("onclick") or "")
    m = re.search(r"""(?:window\.open|location\.href\s*=)\s*['"]([^'"]+)['"]""", onclick, re.IGNORECASE)
    if m:
        return urljoin(base_url, m.group(1))
    child_a = el.find("a", href=True)
    if child_a:
        ch_href = child_a.get("href", "").strip()
        if ch_href and not ch_href.startswith("#") and not ch_href.lower().startswith("javascript:"):
            return urljoin(base_url, ch_href)
    return None

def parse_svista_links(html_text, base_url):
    soup = BeautifulSoup(html_text, "html.parser")
    found = {}

    for el in soup.find_all(["a", "button", "input", "div", "span"]):
        candidate_url = extract_url_from_element(el, base_url)
        label_text = " ".join(
            filter(None, [
                el.get_text(" ", strip=True),
                str(el.get("value") or ""),
                str(el.get("title") or ""),
                str(el.get("aria-label") or ""),
                str(el.get("id") or ""),
                " ".join(el.get("class") or []),
            ])
        ).lower()

        if candidate_url:
            low_url = candidate_url.lower()
            if "rld" in low_url or re.search(r"\brld\b", label_text):
                found.setdefault("rld", candidate_url)
            if "rem" in low_url or re.search(r"\brem\b", label_text):
                found.setdefault("rem", candidate_url)

    for m in re.finditer(r"""https?://[^\s"'<>()]+""", html_text, re.IGNORECASE):
        raw_u = m.group(0).rstrip(".,;]")
        low_u = raw_u.lower()
        if "rld" in low_u and "keyhosting" in low_u:
            found.setdefault("rld", raw_u)
        elif "rem" in low_u and "keyhosting" in low_u:
            found.setdefault("rem", raw_u)

    return found

def refresh_svista_links():
    headers = {"User-Agent": "Mozilla/5.0"}
    checked_at = now_iso()
    try:
        resp = requests.get(SVISTA_URL, headers=headers, timeout=15)
        resp.raise_for_status()
        parsed = parse_svista_links(resp.text, resp.url)
        changed_keys = []
        with links_lock:
            site_links["last_check"] = checked_at
            site_links["last_error"] = None
            site_links["check_count"] = site_links.get("check_count", 0) + 1
            for key in ("rem", "rld"):
                new_val = parsed.get(key)
                if new_val and new_val != site_links[key]:
                    site_links[key] = new_val
                    changed_keys.append(key.upper())
                    logging.info(f"Aggiornato link {key.upper()} da svista.html: {new_val}")
            if changed_keys or site_links["last_update"] is None:
                site_links["last_update"] = checked_at
            site_links["last_changed_keys"] = changed_keys
            snapshot = dict(site_links)
        return True, snapshot, len(changed_keys) > 0, changed_keys
    except Exception as e:
        logging.warning(f"Errore controllo svista.html: {e}")
        with links_lock:
            site_links["last_check"] = checked_at
            site_links["last_error"] = str(e)
            site_links["check_count"] = site_links.get("check_count", 0) + 1
            snapshot = dict(site_links)
        return False, snapshot, False, []

def svista_poller_loop():
    while True:
        refresh_svista_links()
        time.sleep(max(30, SVISTA_POLL_SECONDS))

def handle_dcc_send(filename, ip_int, port, filesize):
    ip_addr = socket.inet_ntoa(struct.pack("!I", int(ip_int)))
    port, filesize = int(port), int(filesize)
    safe_filename = os.path.basename(filename.strip('"'))
    filepath = os.path.join(DOWNLOAD_DIR, safe_filename)
    with status_lock:
        downloads_status[safe_filename] = {
            "filename": safe_filename,
            "received": 0,
            "total": filesize,
            "percent": 0,
            "status": "In download...",
        }
    try:
        dcc_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        dcc_sock.settimeout(30)
        dcc_sock.connect((ip_addr, port))
        bytes_received = 0
        with open(filepath, "wb") as f:
            while bytes_received < filesize:
                chunk = dcc_sock.recv(16384)
                if not chunk:
                    break
                f.write(chunk)
                bytes_received += len(chunk)
                dcc_sock.sendall(struct.pack("!I", bytes_received & 0xFFFFFFFF))
                if filesize > 0:
                    with status_lock:
                        downloads_status[safe_filename]["received"] = bytes_received
                        downloads_status[safe_filename]["percent"] = round((bytes_received / filesize) * 100, 1)
        dcc_sock.close()
        with status_lock:
            downloads_status[safe_filename]["status"] = "Completato"
            downloads_status[safe_filename]["percent"] = 100
    except Exception as e:
        with status_lock:
            downloads_status[safe_filename]["status"] = f"Errore: {e}"

class IRCClient:
    def __init__(self):
        self.sock = None
        self.connected = False
        self.joined = False
        self.first_connection_done = False
        self.manual_disconnect = False
        self.lock = threading.Lock()
        self.worker_thread = None

    def start_background_loop(self):
        with self.lock:
            if self.worker_thread and self.worker_thread.is_alive():
                return
            self.manual_disconnect = False
            self.worker_thread = threading.Thread(target=self.connect_and_run, daemon=True)
            self.worker_thread.start()

    def connect_manual(self):
        with self.lock:
            self.manual_disconnect = False
            if self.connected:
                return True, "Già connesso al server IRC."
            if not (self.worker_thread and self.worker_thread.is_alive()):
                self.worker_thread = threading.Thread(target=self.connect_and_run, daemon=True)
                self.worker_thread.start()
        return True, "Connessione IRC avviata."

    def disconnect_manual(self):
        with self.lock:
            self.manual_disconnect = True
            sock = self.sock
            self.sock = None
            self.connected = False
            self.joined = False
        if sock:
            try:
                sock.sendall(b"QUIT :Disconnessione manuale\r\n")
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass
        return True, "Disconnesso dal server IRC."

    def connect_and_run(self):
        while True:
            with self.lock:
                if self.manual_disconnect:
                    break
            try:
                new_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                new_sock.settimeout(30)
                new_sock.connect((IRC_SERVER, IRC_PORT))
                with self.lock:
                    if self.manual_disconnect:
                        new_sock.close()
                        break
                    self.sock = new_sock
                    self.connected = True
                    self.joined = False
                self.send_raw(f"NICK {IRC_NICK}")
                self.send_raw(f"USER {IRC_NICK} 0 * :TrueNAS IRC Downloader")
                self.listen_loop()
            except Exception:
                with self.lock:
                    sock = self.sock
                    self.sock = None
                    self.connected = False
                    self.joined = False
                if sock:
                    try:
                        sock.close()
                    except Exception:
                        pass
            with self.lock:
                if self.manual_disconnect:
                    break
            time.sleep(15)

    def send_raw(self, msg):
        with self.lock:
            sock = self.sock
        if sock:
            sock.sendall((msg + "\r\n").encode("utf-8"))

    def send_xdcc_or_text(self, text):
        if not self.connected or not self.joined:
            return False, "Non ancora connesso al canale."
        clean = re.sub(r"\s+", " ", text.strip())
        m = re.match(r"^/msg\s+(\S+)\s+(.+)$", clean, re.IGNORECASE)
        if m:
            self.send_raw(f"PRIVMSG {m.group(1)} :{m.group(2).strip()}")
            return True, f"Comando inviato al bot {m.group(1)}: {m.group(2).strip()}"
        self.send_raw(f"PRIVMSG {IRC_CHANNEL} :{clean}")
        return True, f"Inviato in {IRC_CHANNEL}: {clean}"

    def listen_loop(self):
        buffer = ""
        while True:
            with self.lock:
                if self.manual_disconnect or not self.connected or not self.sock:
                    break
                sock = self.sock
            try:
                raw = sock.recv(4096)
                if not raw:
                    break
                buffer += raw.decode("utf-8", errors="ignore")
                while "\r\n" in buffer:
                    line, buffer = buffer.split("\r\n", 1)
                    self.handle_line(line)
            except socket.timeout:
                continue
            except Exception:
                break
        with self.lock:
            sock = self.sock
            self.sock = None
            self.connected = False
            self.joined = False
        if sock:
            try:
                sock.close()
            except Exception:
                pass

    def handle_line(self, line):
        if line.startswith("PING "):
            self.send_raw(f"PONG {line.split(' ', 1)[1]}")
            return
        if " 001 " in line:
            self.send_raw(f"JOIN {IRC_CHANNEL}")
        if f" 366 {IRC_NICK} {IRC_CHANNEL}" in line:
            with self.lock:
                self.joined = True
                first_done = self.first_connection_done
                if not self.first_connection_done:
                    self.first_connection_done = True
            if not first_done:
                self.send_raw(f"PRIVMSG {IRC_CHANNEL} :ciao")
        dcc_match = re.search(r'PRIVMSG\s+\S+\s+:\x01DCC SEND\s+(".*?"|\S+)\s+(\d+)\s+(\d+)\s+(\d+)\x01', line)
        if dcc_match:
            threading.Thread(target=handle_dcc_send, args=dcc_match.groups(), daemon=True).start()

irc_bot = IRCClient()

@app.route("/")
def index():
    with links_lock:
        snap = dict(site_links)
    return render_template(
        "index.html",
        channel=IRC_CHANNEL,
        server=IRC_SERVER,
        rem_url=snap["rem"],
        rld_url=snap["rld"],
        svista_url=snap["svista_url"],
    )

@app.route("/api/links", methods=["GET"])
def api_links():
    with links_lock:
        return jsonify({"ok": True, "links": dict(site_links)})

@app.route("/api/refresh-links", methods=["POST"])
def api_refresh_links():
    ok, snap, changed, changed_keys = refresh_svista_links()
    return jsonify({
        "ok": ok,
        "changed": changed,
        "changed_keys": changed_keys,
        "links": snap,
    })

@app.route("/api/send-irc", methods=["POST"])
def api_send_irc():
    text = (request.get_json() or {}).get("text", "").strip()
    if not text:
        return jsonify({"ok": False, "error": "Comando vuoto."})
    ok, msg = irc_bot.send_xdcc_or_text(text)
    return jsonify({"ok": ok, "message": msg})

@app.route("/api/irc/connect", methods=["POST"])
def api_irc_connect():
    ok, msg = irc_bot.connect_manual()
    time.sleep(0.3)
    return jsonify({"ok": ok, "message": msg, "irc_connected": irc_bot.connected, "irc_joined": irc_bot.joined})

@app.route("/api/irc/disconnect", methods=["POST"])
def api_irc_disconnect():
    ok, msg = irc_bot.disconnect_manual()
    return jsonify({"ok": ok, "message": msg, "irc_connected": irc_bot.connected, "irc_joined": irc_bot.joined})

@app.route("/api/status", methods=["GET"])
def api_status():
    with status_lock:
        dl_list = list(downloads_status.values())
    with links_lock:
        snap = dict(site_links)
    return jsonify({
        "irc_connected": irc_bot.connected,
        "irc_joined": irc_bot.joined,
        "manual_disconnect": irc_bot.manual_disconnect,
        "downloads": dl_list,
        "links": snap,
    })

if __name__ == "__main__":
    threading.Thread(target=svista_poller_loop, daemon=True).start()
    irc_bot.start_background_loop()
    app.run(host="0.0.0.0", port=8080)
```[cite: 2]

---

### 2. `app/templates/index.html`

```html
<!DOCTYPE html>
<html lang="it">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>IRC XDCC Downloader</title>
  <style>
    body { font-family: Arial, sans-serif; background: #12151c; color: #eef2f7; margin: 0; padding: 20px; }
    .wrap { max-width: 1100px; margin: 0 auto; display: grid; gap: 18px; }
    .card { background: #1b202b; border: 1px solid #2b3344; border-radius: 10px; padding: 16px; }
    h2 { margin: 0 0 12px 0; font-size: 18px; }
    .tabs { display: flex; gap: 8px; margin-bottom: 12px; }
    .tab-btn { padding: 8px 18px; border-radius: 8px; border: 1px solid #394359; background: #12161f; color: #c9d4e8; font-weight: bold; cursor: pointer; }
    .tab-btn.active { background: #2d7ff9; border-color: #2d7ff9; color: #fff; }
    .row { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
    input[type="text"] { flex: 1; min-width: 260px; padding: 10px 12px; border-radius: 8px; border: 1px solid #394359; background: #0f131a; color: #fff; font-size: 14px; }
    button, a.btn { padding: 10px 16px; border-radius: 8px; border: none; background: #2d7ff9; color: #fff; font-weight: bold; cursor: pointer; text-decoration: none; font-size: 14px; }
    button:hover, a.btn:hover { background: #1e68d8; }
    button:disabled { opacity: 0.6; cursor: not-allowed; }
    button.secondary { background: #2a3346; }
    button.secondary:hover { background: #38445d; }
    button.danger { background: #9e3b3b; }
    button.danger:hover { background: #b84545; }
    .muted { color: #9aa6bc; font-size: 13px; margin-top: 8px; }
    .feedback { margin-top: 10px; padding: 10px 12px; border-radius: 8px; font-size: 13px; border: 1px solid #2c3548; background: #12161f; }
    .feedback.updated { border-color: #2ea05b; background: #13281d; color: #7ef0a6; font-weight: bold; }
    .feedback.checked { border-color: #365f9e; background: #121d2f; color: #9ec5ff; }
    .feedback.err { border-color: #9e3b3b; background: #2b1414; color: #ff9e9e; }
    iframe { width: 100%; height: 480px; border: 1px solid #2b3344; border-radius: 8px; background: #fff; margin-top: 12px; }
    .status-ok { color: #4cd97b; font-weight: bold; }
    .status-warn { color: #ffb84d; font-weight: bold; }
    .msg { margin-top: 10px; padding: 10px; border-radius: 8px; background: #12161f; border: 1px solid #2c3548; white-space: pre-wrap; }
    table { width: 100%; border-collapse: collapse; margin-top: 10px; }
    th, td { text-align: left; padding: 8px; border-bottom: 1px solid #293142; font-size: 13px; }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="card">
      <h2>Stato IRC</h2>
      <div class="row" style="justify-content: space-between;">
        <div>
          <div id="irc-status" class="status-warn">Controllo connessione IRC...</div>
          <div class="muted">Server: {{ server }} — Canale: {{ channel }}</div>
        </div>
        <div>
          <button type="button" id="irc-toggle-btn" class="danger" onclick="toggleIrcConnection()">Disconnetti IRC</button>
        </div>
      </div>
    </div>

    <div class="card">
      <h2>1. Ricerca su sito (REM / RLD)</h2>
      <div class="tabs">
        <button type="button" class="tab-btn active" id="tab-rem" onclick="switchTab('rem')">REM</button>
        <button type="button" class="tab-btn" id="tab-rld" onclick="switchTab('rld')">RLD</button>
      </div>
      <div class="row">
        <input type="text" id="site-url" value="{{ rem_url }}" oninput="onManualUrlEdit()" />
        <button type="button" onclick="loadFrame()">Carica riquadro</button>
        <a class="btn" id="open-tab-btn" href="{{ rem_url }}" target="_blank" rel="noopener">Apri in nuova scheda</a>
        <button type="button" class="secondary" id="refresh-btn" onclick="forceRefreshLinks()">Controlla svista ora</button>
      </div>
      <div id="svista-feedback" class="feedback checked">Sincronizzazione attiva con {{ svista_url }} — in attesa del primo controllo...</div>
      <div class="muted" id="svista-meta"></div>
      <iframe id="site-frame" src="{{ rem_url }}"></iframe>
    </div>

    <div class="card">
      <h2>2. Invio comando / link a IRC</h2>
      <div class="row">
        <input type="text" id="irc-input" placeholder="Incolla qui il link o comando XDCC (es. /msg BOT xdcc send #123)" />
        <button type="button" onclick="sendToIrc()">Invia a IRC</button>
      </div>
      <div id="irc-msg" class="msg" style="display:none;"></div>
    </div>

    <div class="card">
      <h2>Download DCC</h2>
      <table>
        <thead>
          <tr><th>File</th><th>Progresso</th><th>Stato</th></tr>
        </thead>
        <tbody id="dl-body">
          <tr><td colspan="3" class="muted">Nessun download attivo</td></tr>
        </tbody>
      </table>
    </div>
  </div>

  <script>
    let activeTab = "rem";
    let lastSeenUpdate = null;
    let lastSeenCheckCount = 0;
    let ircIsConnected = false;

    const tabUrls = {
      rem: {{ rem_url | tojson }},
      rld: {{ rld_url | tojson }}
    };

    function applyActiveTabToUi(reloadIframe = true) {
      document.getElementById("tab-rem").classList.toggle("active", activeTab === "rem");
      document.getElementById("tab-rld").classList.toggle("active", activeTab === "rld");
      const url = tabUrls[activeTab] || "";
      document.getElementById("site-url").value = url;
      document.getElementById("open-tab-btn").href = url;
      if (reloadIframe) {
        document.getElementById("site-frame").src = url;
      }
    }

    function switchTab(tab) {
      activeTab = tab;
      applyActiveTabToUi(true);
    }

    function onManualUrlEdit() {
      const val = document.getElementById("site-url").value.trim();
      tabUrls[activeTab] = val;
      document.getElementById("open-tab-btn").href = val;
    }

    function loadFrame() {
      const url = document.getElementById("site-url").value.trim();
      if (!url) return;
      tabUrls[activeTab] = url;
      document.getElementById("open-tab-btn").href = url;
      document.getElementById("site-frame").src = url;
    }

    function showFeedback(text, type = "checked") {
      const box = document.getElementById("svista-feedback");
      box.className = "feedback " + type;
      box.textContent = text;
    }

    function applyLinksSnapshot(links, manualAction = false) {
      if (!links) return;
      let activeUrlChanged = false;

      if (links.rem && links.rem !== tabUrls.rem) {
        tabUrls.rem = links.rem;
        if (activeTab === "rem") activeUrlChanged = true;
      }
      if (links.rld && links.rld !== tabUrls.rld) {
        tabUrls.rld = links.rld;
        if (activeTab === "rld") activeUrlChanged = true;
      }
      if (activeUrlChanged) {
        applyActiveTabToUi(true);
      }

      const meta = document.getElementById("svista-meta");
      const parts = [];
      if (links.last_check) parts.push("Ultimo controllo: " + links.last_check);
      if (links.last_update) parts.push("Ultimo aggiornamento link: " + links.last_update);
      meta.textContent = parts.join(" — ");

      if (links.last_error) {
        showFeedback("Errore durante il controllo di svista.html: " + links.last_error, "err");
        return;
      }

      const changedKeys = links.last_changed_keys || [];
      const hasNewUpdate = links.last_update && links.last_update !== lastSeenUpdate;
      const hasNewCheck = (links.check_count || 0) !== lastSeenCheckCount;

      if (hasNewUpdate && changedKeys.length > 0) {
        lastSeenUpdate = links.last_update;
        lastSeenCheckCount = links.check_count || lastSeenCheckCount;
        showFeedback(
          "Link aggiornato automaticamente da svista.html per: " + changedKeys.join(", ") + " (" + links.last_update + ")",
          "updated"
        );
      } else if (manualAction || hasNewCheck) {
        lastSeenCheckCount = links.check_count || lastSeenCheckCount;
        if (links.last_update) lastSeenUpdate = links.last_update;
        showFeedback(
          "Controllo completato su svista.html (" + (links.last_check || "") + "): nessun cambio rispetto ai link già attivi.",
          "checked"
        );
      }
    }

    async function forceRefreshLinks() {
      const btn = document.getElementById("refresh-btn");
      btn.disabled = true;
      btn.textContent = "Controllo in corso...";
      try {
        const res = await fetch("/api/refresh-links", { method: "POST" });
        const data = await res.json();
        if (data.links) applyLinksSnapshot(data.links, true);
      } catch (e) {
        showFeedback("Errore di rete durante il controllo di svista.html", "err");
      } finally {
        btn.disabled = false;
        btn.textContent = "Controlla svista ora";
      }
    }

    async function sendToIrc() {
      const input = document.getElementById("irc-input");
      const text = input.value.trim();
      const box = document.getElementById("irc-msg");
      if (!text) return;
      const res = await fetch("/api/send-irc", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text })
      });
      const data = await res.json();
      box.style.display = "block";
      box.textContent = data.message || data.error || "Operazione completata.";
      if (data.ok) input.value = "";
    }

    async function toggleIrcConnection() {
      const btn = document.getElementById("irc-toggle-btn");
      const el = document.getElementById("irc-status");
      btn.disabled = true;
      const endpoint = ircIsConnected ? "/api/irc/disconnect" : "/api/irc/connect";
      el.className = "status-warn";
      el.textContent = ircIsConnected ? "Disconnessione dal server IRC in corso..." : "Connessione al server IRC in corso...";
      try {
        await fetch(endpoint, { method: "POST" });
        await refreshStatus();
      } catch (e) {}
      finally {
        btn.disabled = false;
      }
    }

    async function refreshStatus() {
      try {
        const res = await fetch("/api/status");
        const data = await res.json();
        const el = document.getElementById("irc-status");
        const btn = document.getElementById("irc-toggle-btn");

        ircIsConnected = Boolean(data.irc_connected);
        if (ircIsConnected) {
          btn.textContent = "Disconnetti IRC";
          btn.className = "danger";
        } else {
          btn.textContent = "Connetti IRC";
          btn.className = "";
        }

        if (data.irc_connected && data.irc_joined) {
          el.className = "status-ok";
          el.textContent = "Connesso e unito al canale IRC";
        } else if (data.irc_connected) {
          el.className = "status-warn";
          el.textContent = "Connesso al server IRC, in attesa di entrare nel canale...";
        } else if (data.manual_disconnect) {
          el.className = "status-warn";
          el.textContent = "Disconnesso manualmente dal server IRC";
        } else {
          el.className = "status-warn";
          el.textContent = "Disconnesso dal server IRC (riconnessione automatica)";
        }

        if (data.links) applyLinksSnapshot(data.links, false);

        const tbody = document.getElementById("dl-body");
        if (data.downloads && data.downloads.length > 0) {
          tbody.innerHTML = data.downloads.map(d =>
            `<tr><td>${d.filename}</td><td>${d.percent}%</td><td>${d.status}</td></tr>`
          ).join("");
        }
      } catch (e) {}
    }

    applyActiveTabToUi(true);
    setInterval(refreshStatus, 2500);
    refreshStatus();
  </script>
</body>
</html>
```[cite: 1]

---

### 3. `Dockerfile` (nella radice)

```dockerfile
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/ /app/
ENV PYTHONUNBUFFERED=1
EXPOSE 8080
CMD ["python", "/app/app.py"]
```[cite: 3]

---

### 4. `requirements.txt` (nella radice)

```text
flask==3.1.0
requests==2.32.3
beautifulsoup4==4.12.3
```[cite: 4]

Vuoi che incolli anche il file del workflow `.github/workflows/docker-publish.yml` separato così hai tutto in un blocco unico per ciascun file?
