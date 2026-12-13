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
DOWNLOAD_DIR = os.getenv("DOWNLOAD_DIR", "/downloads")
NAS_ROOT_DIR = os.getenv("NAS_ROOT_DIR", "/nas_smb")

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)
if os.path.isdir(NAS_ROOT_DIR):
    os.makedirs(NAS_ROOT_DIR, exist_ok=True)

app = Flask(__name__)

downloads_status = {}
status_lock = threading.Lock()

dest_lock = threading.Lock()
selected_download_dir = os.path.realpath(DOWNLOAD_DIR)

folders_cache = {"ts": 0.0, "items": []}
folders_cache_lock = threading.Lock()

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

def invalidate_folders_cache():
    with folders_cache_lock:
        folders_cache["ts"] = 0.0
        folders_cache["items"] = []

def sanitize_folder_name(raw_name):
    name = (raw_name or "").strip()
    if not name or name in (".", ".."):
        return None
    if "/" in name or "\\" in name or "\x00" in name:
        return None
    if name.startswith(".") or name == "@eaDir":
        return None
    return name

def get_protected_root_dirs():
    roots = {os.path.realpath(DOWNLOAD_DIR)}
    if NAS_ROOT_DIR:
        roots.add(os.path.realpath(NAS_ROOT_DIR))
    return roots

def _collect_limited_dirs(base_dir, max_depth=1):
    found = []
    if not base_dir or not os.path.isdir(base_dir):
        return found
    root_real = os.path.realpath(base_dir)
    found.append(root_real)

    def _walk_level(current_path, depth):
        if depth > max_depth:
            return
        try:
            with os.scandir(current_path) as it:
                entries = sorted(
                    (
                        e for e in it
                        if e.is_dir(follow_symlinks=False)
                        and not e.name.startswith(".")
                        and e.name != "@eaDir"
                    ),
                    key=lambda e: e.name.lower(),
                )
        except OSError:
            return
        for entry in entries:
            full_real = os.path.realpath(entry.path)
            if full_real == root_real or full_real.startswith(root_real + os.sep):
                if full_real not in found:
                    found.append(full_real)
                if depth < max_depth:
                    _walk_level(full_real, depth + 1)

    _walk_level(root_real, 1)
    return found

def list_allowed_folders(force_refresh=False):
    now_ts = time.monotonic()
    with folders_cache_lock:
        if not force_refresh and (now_ts - folders_cache["ts"]) < 30 and folders_cache["items"]:
            return list(folders_cache["items"])

    folders = []
    if os.path.isdir(DOWNLOAD_DIR):
        folders.append(os.path.realpath(DOWNLOAD_DIR))

    if os.path.isdir(NAS_ROOT_DIR):
        nas_real = os.path.realpath(NAS_ROOT_DIR)
        folders.extend(_collect_limited_dirs(nas_real, max_depth=1))
        for sub_name in ("Media", "media"):
            sub_path = os.path.join(nas_real, sub_name)
            if os.path.isdir(sub_path):
                folders.extend(_collect_limited_dirs(sub_path, max_depth=1))
                for media_cat in ("Film", "film", "Serie TV", "Serie", "serie"):
                    cat_path = os.path.join(sub_path, media_cat)
                    if os.path.isdir(cat_path):
                        folders.extend(_collect_limited_dirs(cat_path, max_depth=1))

    with dest_lock:
        curr_sel = selected_download_dir
    if curr_sel and os.path.isdir(curr_sel) and curr_sel not in folders:
        folders.append(curr_sel)

    unique = []
    for p in folders:
        if p not in unique:
            unique.append(p)

    with folders_cache_lock:
        folders_cache["ts"] = time.monotonic()
        folders_cache["items"] = list(unique)
    return unique

def resolve_safe_target_dir(candidate_dir):
    allowed = list_allowed_folders()
    if candidate_dir:
        cand_real = os.path.realpath(candidate_dir)
        if cand_real in allowed and os.path.isdir(cand_real):
            return cand_real
    with dest_lock:
        curr = os.path.realpath(selected_download_dir)
    if curr in allowed and os.path.isdir(curr):
        return curr
    return os.path.realpath(DOWNLOAD_DIR)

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

def handle_dcc_send(filename, ip_int, port, filesize, target_dir=None):
    ip_addr = socket.inet_ntoa(struct.pack("!I", int(ip_int)))
    port, filesize = int(port), int(filesize)
    safe_filename = os.path.basename(filename.strip('"'))
    save_dir = resolve_safe_target_dir(target_dir)
    os.makedirs(save_dir, exist_ok=True)
    filepath = os.path.join(save_dir, safe_filename)

    with status_lock:
        downloads_status[safe_filename] = {
            "filename": safe_filename,
            "dest_dir": save_dir,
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
            target_dir = resolve_safe_target_dir(None)
            threading.Thread(
                target=handle_dcc_send,
                args=(*dcc_match.groups(), target_dir),
                daemon=True
            ).start()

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

@app.route("/api/folders", methods=["GET"])
def api_folders():
    force = request.args.get("refresh") == "1"
    folders = list_allowed_folders(force_refresh=force)
    current_dir = resolve_safe_target_dir(None)
    return jsonify({
        "ok": True,
        "folders": folders,
        "selected_dir": current_dir,
        "nas_root": NAS_ROOT_DIR,
        "nas_mounted": os.path.isdir(NAS_ROOT_DIR),
    })

@app.route("/api/select-folder", methods=["POST"])
def api_select_folder():
    global selected_download_dir
    folder = ((request.get_json() or {}).get("folder") or "").strip()
    allowed = list_allowed_folders()
    cand_real = os.path.realpath(folder)
    if cand_real not in allowed or not os.path.isdir(cand_real):
        return jsonify({"ok": False, "error": "Cartella non valida o non consentita."})
    with dest_lock:
        selected_download_dir = cand_real
    return jsonify({"ok": True, "selected_dir": cand_real})

@app.route("/api/create-folder", methods=["POST"])
def api_create_folder():
    global selected_download_dir
    payload = request.get_json() or {}
    parent_dir = (payload.get("parent_dir") or "").strip()
    folder_name = sanitize_folder_name(payload.get("name"))

    if not folder_name:
        return jsonify({"ok": False, "error": "Nome cartella non valido (non usare /, \\, .. o cartelle nascoste)."})

    allowed = list_allowed_folders()
    parent_real = os.path.realpath(parent_dir) if parent_dir else resolve_safe_target_dir(None)
    if parent_real not in allowed or not os.path.isdir(parent_real):
        return jsonify({"ok": False, "error": "Cartella padre non valida o non consentita."})

    new_path = os.path.realpath(os.path.join(parent_real, folder_name))
    if not new_path.startswith(parent_real + os.sep):
        return jsonify({"ok": False, "error": "Percorso di destinazione non consentito."})

    try:
        os.makedirs(new_path, exist_ok=True)
    except OSError as e:
        return jsonify({"ok": False, "error": f"Errore nella creazione della cartella: {e}"})

    invalidate_folders_cache()
    with dest_lock:
        selected_download_dir = new_path
    folders = list_allowed_folders(force_refresh=True)
    return jsonify({
        "ok": True,
        "message": f"Cartella creata e selezionata: {new_path}",
        "selected_dir": new_path,
        "folders": folders,
    })

@app.route("/api/rename-folder", methods=["POST"])
def api_rename_folder():
    global selected_download_dir
    payload = request.get_json() or {}
    target_dir = (payload.get("target_dir") or "").strip()
    new_name = sanitize_folder_name(payload.get("new_name"))

    if not new_name:
        return jsonify({"ok": False, "error": "Nuovo nome cartella non valido (non usare /, \\, .. o cartelle nascoste)."})

    allowed = list_allowed_folders()
    src_real = os.path.realpath(target_dir) if target_dir else resolve_safe_target_dir(None)
    if src_real not in allowed or not os.path.isdir(src_real):
        return jsonify({"ok": False, "error": "Cartella da rinominare non valida o non consentita."})

    if src_real in get_protected_root_dirs():
        return jsonify({"ok": False, "error": "Non è consentito rinominare la cartella radice principale."})

    parent_real = os.path.dirname(src_real)
    dst_real = os.path.realpath(os.path.join(parent_real, new_name))

    if src_real == dst_real:
        return jsonify({"ok": True, "message": "Il nome della cartella è già questo.", "selected_dir": src_real})

    if os.path.exists(dst_real):
        return jsonify({"ok": False, "error": "Esiste già una cartella o un elemento con questo nome."})

    try:
        os.rename(src_real, dst_real)
    except OSError as e:
        return jsonify({"ok": False, "error": f"Errore durante la rinomina: {e}"})

    invalidate_folders_cache()
    with dest_lock:
        if selected_download_dir == src_real or selected_download_dir.startswith(src_real + os.sep):
            selected_download_dir = dst_real + selected_download_dir[len(src_real):]
        curr_sel = selected_download_dir

    folders = list_allowed_folders(force_refresh=True)
    return jsonify({
        "ok": True,
        "message": f"Cartella rinominata in: {dst_real}",
        "selected_dir": curr_sel,
        "folders": folders,
    })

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
    global selected_download_dir
    payload = request.get_json() or {}
    text = (payload.get("text") or "").strip()
    folder = (payload.get("folder") or "").strip()
    if folder:
        allowed = list_allowed_folders()
        cand_real = os.path.realpath(folder)
        if cand_real in allowed and os.path.isdir(cand_real):
            with dest_lock:
                selected_download_dir = cand_real
    if not text:
        return jsonify({"ok": False, "error": "Comando vuoto."})
    ok, msg = irc_bot.send_xdcc_or_text(text)
    return jsonify({"ok": ok, "message": msg, "selected_dir": resolve_safe_target_dir(None)})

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
        "selected_dir": resolve_safe_target_dir(None),
        "downloads": dl_list,
        "links": snap,
    })

if __name__ == "__main__":
    threading.Thread(target=svista_poller_loop, daemon=True).start()
    irc_bot.start_background_loop()
    app.run(host="0.0.0.0", port=8080)
