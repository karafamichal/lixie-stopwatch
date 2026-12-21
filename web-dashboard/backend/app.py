import os
import io
import base64
import re
import json
import time
import secrets
import hashlib
import sqlite3
import threading
from datetime import datetime, timedelta
from flask import Flask, jsonify, request, send_from_directory, send_file, abort, session, g
from flask_cors import CORS
from flask_sock import Sock
from sqlalchemy import text, inspect as sa_inspect
from werkzeug.security import generate_password_hash, check_password_hash
from models import db, Client, Project, App, Device, TimeLog, AppSetting, BUILTIN_APPS


# ─── Real-time hub ───────────────────────────────────────────────────────────
# In-memory: snapshot of every device's current state + the set of dashboards
# subscribed to live updates. Single-worker deployment assumed (see README /
# service file). For multi-worker scaling, swap this for a Redis pub/sub.
_live_lock        = threading.Lock()
_live_states      = {}    # hardware_id -> last state dict
_live_subscribers = set() # subscriber WebSocket handles (dashboards)
_device_sockets   = {}    # hardware_id -> active device WebSocket handle
_device_settings  = {}    # hardware_id -> {"color": "#RRGGBB", "brightness": int}


def _broadcast(payload: str):
    """Send a serialized JSON string to every dashboard subscriber.
    Dead sockets are silently dropped from the set.
    """
    dead = []
    with _live_lock:
        targets = list(_live_subscribers)
    for ws in targets:
        try:
            ws.send(payload)
        except Exception:
            dead.append(ws)
    if dead:
        with _live_lock:
            for d in dead:
                _live_subscribers.discard(d)


def _send_to_device(hw_id: str, payload: dict) -> bool:
    """Push a JSON payload to a specific device's WebSocket. Returns True if
    the device is currently online; False otherwise (caller can choose to
    cache the payload for the next reconnect).
    """
    with _live_lock:
        ws = _device_sockets.get(hw_id)
    if ws is None:
        return False
    try:
        ws.send(json.dumps(payload))
        return True
    except Exception:
        with _live_lock:
            if _device_sockets.get(hw_id) is ws:
                _device_sockets.pop(hw_id, None)
        return False


# LED digit style shared by the clock and projects (parsed by the firmware's
# LedDisplay::parseStyle):
#   ''                          plain colour
#   'd:#RRGGBB,...' (6 colours) one colour per digit, H H M M S S
#   'c:SEC:#RRGGBB,...' (2..8)  all digits fade through the colours every SEC s
_HEX = r'#[0-9A-F]{6}'
_LED_STYLE_RE = re.compile(
    rf'(d:({_HEX},){{5}}{_HEX}|c:(\d{{1,4}}):({_HEX},){{1,7}}{_HEX})?')


def _led_style(value):
    """Normalised style string, or abort(400)."""
    v = str(value or '').strip().upper().replace('D:', 'd:').replace('C:', 'c:')
    m = _LED_STYLE_RE.fullmatch(v)
    if not m or (m.group(3) and not 1 <= int(m.group(3)) <= 3600):
        abort(400, description='led style must be "", "d:" + 6 colours or "c:SEC:" + 2-8 colours')
    return v


def _migrate(app):
    """Add new columns to existing tables without losing data."""
    with app.app_context():
        inspector = sa_inspect(db.engine)
        existing_tables = inspector.get_table_names()

        def cols(table):
            if table not in existing_tables:
                return set()
            return {c['name'] for c in inspector.get_columns(table)}

        pending = []

        if 'client' in existing_tables:
            if 'color' not in cols('client'):
                pending.append("ALTER TABLE client ADD COLUMN color VARCHAR(7) NOT NULL DEFAULT '#FF8000'")

        if 'project' in existing_tables:
            if 'color' not in cols('project'):
                pending.append("ALTER TABLE project ADD COLUMN color VARCHAR(7) NOT NULL DEFAULT '#FF8000'")
            if 'completed' not in cols('project'):
                pending.append('ALTER TABLE project ADD COLUMN completed BOOLEAN NOT NULL DEFAULT 0')
            if 'completed_at' not in cols('project'):
                pending.append('ALTER TABLE project ADD COLUMN completed_at DATETIME')
            if 'budget_hours' not in cols('project'):
                pending.append('ALTER TABLE project ADD COLUMN budget_hours REAL')
            if 'led_style' not in cols('project'):
                pending.append("ALTER TABLE project ADD COLUMN led_style VARCHAR(80) NOT NULL DEFAULT ''")

        if 'app' in existing_tables:
            if 'hourly_rate' not in cols('app'):
                pending.append('ALTER TABLE app ADD COLUMN hourly_rate REAL')
            if 'logo' not in cols('app'):
                pending.append('ALTER TABLE app ADD COLUMN logo TEXT')

        for tbl in ('client', 'project'):
            if tbl in existing_tables:
                if 'logo' not in cols(tbl):
                    pending.append(f'ALTER TABLE {tbl} ADD COLUMN logo TEXT')

        if 'time_log' in existing_tables:
            if 'app_id' not in cols('time_log'):
                pending.append('ALTER TABLE time_log ADD COLUMN app_id INTEGER REFERENCES app(id)')
            if 'notes' not in cols('time_log'):
                pending.append('ALTER TABLE time_log ADD COLUMN notes TEXT')

        if 'device' in existing_tables:
            have = cols('device')
            for col, ddl in (('mac', 'VARCHAR(17)'), ('ip', 'VARCHAR(45)'), ('fw', 'VARCHAR(32)'),
                             ('ssid', 'VARCHAR(64)'),
                             ('status', "VARCHAR(16) NOT NULL DEFAULT 'pending'"),
                             ('token_hash', 'VARCHAR(64)')):
                if col not in have:
                    pending.append(f'ALTER TABLE device ADD COLUMN {col} {ddl}')

        if pending:
            with db.engine.connect() as conn:
                for stmt in pending:
                    conn.execute(text(stmt))
                conn.commit()


def _seed_apps(app):
    """Insert built-in apps that don't exist yet."""
    with app.app_context():
        existing = {a.name for a in App.query.filter_by(is_builtin=True).all()}
        new_apps = [
            App(
                name=d['name'],
                category=d['category'],
                icon=d['icon'],
                color=d['color'],
                is_builtin=True,
            )
            for d in BUILTIN_APPS
            if d['name'] not in existing
        ]
        if new_apps:
            db.session.add_all(new_apps)
            db.session.commit()


def _get_setting(key, default=None):
    row = db.session.get(AppSetting, key)
    return row.value if row and row.value is not None else default


def _set_setting(key, value):
    row = db.session.get(AppSetting, key)
    if row is None:
        row = AppSetting(key=key)
        db.session.add(row)
    row.value = value
    db.session.commit()


def _secret_key(instance_dir):
    """Session-signing key, generated once and kept next to the database so
    logins survive restarts."""
    path = os.path.join(instance_dir, 'secret_key')
    if not os.path.exists(path):
        with open(path, 'w') as f:
            f.write(secrets.token_hex(32))
    with open(path) as f:
        return f.read().strip()


# Endpoints anyone may call. Everything else under /api/ needs a dashboard
# login once a password has been set, or a device token (see below).
_PUBLIC_ENDPOINTS = {
    ('POST', '/api/v1/devices/enroll'),   # checks the device key itself
    ('GET',  '/api/v1/auth'),
    ('POST', '/api/v1/auth/login'),
    ('POST', '/api/v1/auth/logout'),
}

# The only endpoints an accepted device may call, with X-Device-Id +
# X-Device-Token headers. A device never gets dashboard rights.
_DEVICE_ENDPOINTS = {
    ('GET',  '/api/v1/clients'),
    ('GET',  '/api/v1/projects'),
    ('GET',  '/api/v1/apps'),
    ('POST', '/api/v1/timelogs'),
}

_DEVICE_KEY_RE = re.compile(r'[A-Za-z0-9_-]{16,64}')


def _sha256(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _device_key():
    """Shared key compiled into the firmware (DEVICE_KEY). Generated once."""
    key = _get_setting('device_key')
    if not key:
        key = secrets.token_hex(16)
        _set_setting('device_key', key)
    return key


def _note_device(dev):
    """Record what the device says about itself; caller commits."""
    h = request.headers
    if h.get('X-Device-Mac'):
        dev.mac = h['X-Device-Mac'].strip()[:17]
    if h.get('X-Device-Fw'):
        dev.fw = h['X-Device-Fw'].strip()[:32]
    if 'X-Device-Ssid' in h:
        # Headers arrive latin-1 decoded; SSIDs are usually UTF-8 bytes.
        raw = h['X-Device-Ssid'].encode('latin-1', 'replace')
        dev.ssid = raw.decode('utf-8', 'replace').strip()[:64] or None
    dev.ip = (request.remote_addr or '')[:45] or None
    dev.last_seen = datetime.utcnow()


def _device_from_token():
    """The accepted device named by X-Device-Id whose X-Device-Token matches,
    or None."""
    hw = (request.headers.get('X-Device-Id') or '').strip()
    token = request.headers.get('X-Device-Token') or ''
    if not hw or not token:
        return None
    dev = Device.query.filter_by(hardware_id=hw).first()
    if not dev or not dev.token_hash or dev.status == 'pending' \
            or not secrets.compare_digest(dev.token_hash, _sha256(token)):
        return None
    dev.status = 'active'   # first use proves the device stored its token
    _note_device(dev)
    db.session.commit()
    return dev

# Largest image the OTA endpoint accepts — the default ESP32 OTA partition
# ("app0"/"app1") is 1.9 MB, the biggest common scheme is 3 MB.
_MAX_FIRMWARE_BYTES = 4 * 1024 * 1024


def create_app():
    basedir = os.path.abspath(os.path.dirname(__file__))
    static_dir = os.path.join(basedir, 'static')

    # One-time migration: the SQLite file was renamed from "nixie.db" to
    # "lixie.db" when the project's user-facing name changed. If an upgrade
    # leaves the old file in place and the new one missing, promote the old
    # one so the user's data carries over without manual intervention.
    instance_dir = os.path.join(basedir, 'instance')
    os.makedirs(instance_dir, exist_ok=True)
    old_db = os.path.join(instance_dir, 'nixie.db')
    new_db = os.path.join(instance_dir, 'lixie.db')
    if os.path.exists(old_db) and not os.path.exists(new_db):
        os.rename(old_db, new_db)

    # static_folder=None disables Flask's built-in static handler so our
    # SPA catch-all route runs for every non-API path instead of getting a 404.
    app = Flask(__name__, static_folder=None)
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///' + new_db
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    app.config['SECRET_KEY'] = _secret_key(instance_dir)
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
    app.config['SESSION_COOKIE_SECURE'] = os.environ.get('LIXIE_SECURE_COOKIE') == '1'
    app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)
    # Backups and firmware images are the largest uploads (logos are stored
    # as data URLs inside the DB, so a backup can be a few MB).
    app.config['MAX_CONTENT_LENGTH'] = 64 * 1024 * 1024
    firmware_path = os.path.join(instance_dir, 'firmware.bin')

    CORS(app, resources={r'/api/*': {'origins': '*'}})
    db.init_app(app)
    sock = Sock(app)

    with app.app_context():
        os.makedirs(os.path.join(basedir, 'instance'), exist_ok=True)
        db.create_all()

    _migrate(app)
    _seed_apps(app)

    def _auth_required():
        return bool(_get_setting('password_hash'))

    def _logged_in():
        return not _auth_required() or session.get('auth') is True

    @app.before_request
    def require_login():
        path = request.path
        if not path.startswith('/api/') or request.method == 'OPTIONS':
            return
        if (request.method, path) in _PUBLIC_ENDPOINTS:
            return
        # The WS handler authenticates devices and dashboards itself;
        # firmware downloads are guarded by a random token.
        if path == '/api/v1/ws' or path.startswith('/api/v1/firmware/'):
            return
        if request.headers.get('X-Device-Id'):
            g.device = _device_from_token()
            if g.device is None or (request.method, path) not in _DEVICE_ENDPOINTS:
                abort(401)
            return
        if not _logged_in():
            abort(401)

    # ── Auth ─────────────────────────────────────────────────────────────────

    @app.route('/api/v1/auth', methods=['GET'])
    def auth_status():
        return jsonify({'enabled': _auth_required(), 'authenticated': _logged_in()})

    @app.route('/api/v1/auth/login', methods=['POST'])
    def auth_login():
        data = request.get_json() or {}
        stored = _get_setting('password_hash')
        if not stored:
            return jsonify({'enabled': False, 'authenticated': True})
        if not check_password_hash(stored, str(data.get('password') or '')):
            time.sleep(1)   # ponytail: flat delay, add per-IP lockout if exposed beyond the LAN
            abort(401)
        session.permanent = True
        session['auth'] = True
        return jsonify({'enabled': True, 'authenticated': True})

    @app.route('/api/v1/auth/logout', methods=['POST'])
    def auth_logout():
        session.clear()
        return jsonify({'enabled': _auth_required(), 'authenticated': not _auth_required()})

    @app.route('/api/v1/auth/password', methods=['PUT'])
    def auth_set_password():
        """Set, change or remove (empty `new`) the dashboard password.
        Changing an existing password requires the current one."""
        data = request.get_json() or {}
        stored = _get_setting('password_hash')
        if stored and not check_password_hash(stored, str(data.get('current') or '')):
            abort(400, description='current password is wrong')
        new = str(data.get('new') or '')
        if new and len(new) < 6:
            abort(400, description='password must be at least 6 characters')
        _set_setting('password_hash', generate_password_hash(new) if new else None)
        session.permanent = True
        session['auth'] = True
        return jsonify({'enabled': bool(new), 'authenticated': True})

    # ── Server settings ──────────────────────────────────────────────────────

    @app.route('/api/v1/settings', methods=['GET', 'PUT'])
    def server_settings():
        if request.method == 'PUT':
            data = request.get_json() or {}
            if 'currency' in data:
                cur = str(data['currency'] or '').strip().upper()
                if len(cur) != 3 or not cur.isalpha():
                    abort(400, description='currency must be a 3-letter ISO code, e.g. EUR')
                _set_setting('currency', cur)
        return jsonify({'currency': _get_setting('currency', 'EUR')})

    # ── HTTPS ────────────────────────────────────────────────────────────────

    @app.route('/api/v1/tls', methods=['GET'])
    def tls_info():
        """The private CA install.sh created (instance/tls/ca.crt). Devices pin
        it (SERVER_CA_PEM in config.h); browsers can import it. null when the
        server runs without HTTPS."""
        path = os.path.join(instance_dir, 'tls', 'ca.crt')
        if not os.path.exists(path):
            return jsonify(None)
        with open(path) as f:
            pem = f.read().strip()
        der = base64.b64decode(''.join(
            l for l in pem.splitlines() if l and not l.startswith('-----')))
        fp = hashlib.sha256(der).hexdigest().upper()
        return jsonify({
            'ca_pem': pem,
            'fingerprint': ':'.join(fp[i:i + 2] for i in range(0, len(fp), 2)),
        })

    # ── Device sign-up ───────────────────────────────────────────────────────

    @app.route('/api/v1/device-key', methods=['GET', 'PUT'])
    def device_key():
        """The key new devices sign up with (DEVICE_KEY in config.h). PUT
        with {"key": "..."} sets your own, with no key generates a new one.
        Accepted devices keep their own tokens, so changing it only affects
        devices that still have to sign up."""
        if request.method == 'PUT':
            key = str((request.get_json(silent=True) or {}).get('key') or '').strip()
            if key and not _DEVICE_KEY_RE.fullmatch(key):
                abort(400, description='key must be 16-64 characters: letters, digits, - or _')
            _set_setting('device_key', key or secrets.token_hex(16))
        return jsonify({'key': _device_key()})

    @app.route('/api/v1/devices/enroll', methods=['POST'])
    def device_enroll():
        """A device signs up with the shared key. Unknown devices are added as
        pending; once accepted in the dashboard the next call hands out the
        device's own token (shown once, only its hash is stored)."""
        hw = (request.headers.get('X-Device-Id') or '').strip()[:100]
        key = request.headers.get('X-Device-Key') or ''
        if not hw:
            abort(400, description='X-Device-Id required')
        if not secrets.compare_digest(key, _device_key()):
            abort(403, description='wrong device key')
        dev = Device.query.filter_by(hardware_id=hw).first()
        if dev and dev.status == 'active':
            # Already holds a working token: a leaked key must not get a second
            # one. Revoke the device in the dashboard to pair it again.
            abort(409, description='device already enrolled')
        if not dev:
            dev = Device(hardware_id=hw, status='pending')
            db.session.add(dev)
        _note_device(dev)
        token = None
        if dev.status == 'approved':
            token = secrets.token_urlsafe(32)
            dev.token_hash = _sha256(token)
        db.session.commit()
        if token:
            return jsonify({'status': 'approved', 'token': token})
        return jsonify({'status': 'pending'}), 202

    # ── Backup / restore ─────────────────────────────────────────────────────

    @app.route('/api/v1/backup', methods=['GET'])
    def backup_download():
        src = sqlite3.connect(new_db)
        try:
            data = src.serialize()   # consistent snapshot, even while the app writes
        finally:
            src.close()
        name = f"lixie-backup-{datetime.now().strftime('%Y%m%d-%H%M')}.db"
        return send_file(io.BytesIO(data), as_attachment=True, download_name=name,
                         mimetype='application/vnd.sqlite3')

    @app.route('/api/v1/backup', methods=['POST'])
    def backup_restore():
        f = request.files.get('file')
        data = f.read() if f else b''
        if not data.startswith(b'SQLite format 3\x00'):
            abort(400, description='not a SQLite database file')
        incoming = sqlite3.connect(':memory:')
        try:
            try:
                incoming.deserialize(data)
                tables = {r[0] for r in incoming.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                ok = incoming.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
            except sqlite3.DatabaseError:
                abort(400, description='the database file is damaged')
            if not ok:
                abort(400, description='the database file is damaged')
            if not {'client', 'project', 'time_log'} <= tables:
                abort(400, description='this is not a Lixie StopWatch backup')
            db.session.remove()
            db.engine.dispose()
            live = sqlite3.connect(new_db)
            try:
                incoming.backup(live)   # page-by-page copy into the live file
            finally:
                live.close()
        finally:
            incoming.close()
        db.create_all()
        _migrate(app)
        _seed_apps(app)
        return jsonify({'restored': True})

    # ── Firmware (OTA) ───────────────────────────────────────────────────────

    def _firmware_info():
        if not os.path.exists(firmware_path):
            return None
        return {
            'name':        _get_setting('fw_name'),
            'size':        int(_get_setting('fw_size', 0)),
            'md5':         _get_setting('fw_md5'),
            'uploaded_at': _get_setting('fw_uploaded_at'),
        }

    @app.route('/api/v1/firmware', methods=['GET'])
    def firmware_info():
        return jsonify(_firmware_info())

    @app.route('/api/v1/firmware', methods=['POST'])
    def firmware_upload():
        f = request.files.get('file')
        data = f.read() if f else b''
        # An ESP32 app image starts with 0xE9 and carries the app-descriptor
        # magic 0xABCD5432 at offset 32. The bootloader and the "merged"
        # full-flash image also start with 0xE9 but lack the descriptor —
        # flashing either into the app slot would brick the device.
        if len(data) < 36 or data[0] != 0xE9 or data[32:36] != b'\x32\x54\xcd\xab':
            abort(400, description='not an ESP32 app image — upload <sketch>.ino.bin '
                                   '(not .bootloader.bin, .merged.bin or .partitions.bin)')
        if len(data) > _MAX_FIRMWARE_BYTES:
            abort(400, description='firmware image is too large')
        with open(firmware_path, 'wb') as out:
            out.write(data)
        _set_setting('fw_name', os.path.basename(f.filename or 'firmware.bin'))
        _set_setting('fw_size', str(len(data)))
        _set_setting('fw_md5', hashlib.md5(data).hexdigest())
        _set_setting('fw_uploaded_at', datetime.utcnow().isoformat() + 'Z')
        # New token per upload: the download URL is unguessable and stale
        # links stop working once a newer image replaces this one.
        _set_setting('fw_token', secrets.token_urlsafe(24))
        return jsonify(_firmware_info()), 201

    @app.route('/api/v1/firmware/<token>.bin', methods=['GET'])
    def firmware_download(token):
        expected = _get_setting('fw_token')
        if not expected or not secrets.compare_digest(token, expected) \
                or not os.path.exists(firmware_path):
            abort(404)
        resp = send_file(firmware_path, mimetype='application/octet-stream')
        # ESP32 HTTPUpdate verifies the image against this before booting it.
        resp.headers['x-MD5'] = _get_setting('fw_md5')
        return resp

    @app.route('/api/v1/devices/<int:did>/ota', methods=['POST'])
    def device_ota(did):
        """Tell a connected device to download and flash the uploaded image.
        The device refuses while a session is running and reports the
        outcome in its next state push (`ota_status`)."""
        device = db.get_or_404(Device, did)
        info = _firmware_info()
        if not info:
            abort(400, description='upload a firmware image first')
        delivered = _send_to_device(device.hardware_id, {
            'type': 'ota',
            # Relative to the device's own API_BASE_URL, so it downloads from
            # the same address it already talks to.
            'path': f"/firmware/{_get_setting('fw_token')}.bin",
        })
        return jsonify({'delivered': delivered})

    # ── Clients ──────────────────────────────────────────────────────────────

    @app.route('/api/v1/clients', methods=['GET'])
    def get_clients():
        clients = Client.query.order_by(Client.name).all()
        return jsonify([c.to_dict() for c in clients])

    @app.route('/api/v1/clients', methods=['POST'])
    def create_client():
        data = request.get_json() or {}
        if not data.get('name', '').strip():
            abort(400, description='name is required')
        client = Client(
            name=data['name'].strip(),
            active=data.get('active', True),
            color=data.get('color', '#FF8000'),
            logo=data.get('logo'),
        )
        db.session.add(client)
        db.session.commit()
        return jsonify(client.to_dict()), 201

    @app.route('/api/v1/clients/<int:cid>', methods=['PUT'])
    def update_client(cid):
        client = db.get_or_404(Client, cid)
        data = request.get_json() or {}
        if 'name' in data:
            client.name = data['name'].strip()
        if 'active' in data:
            client.active = bool(data['active'])
        if 'color' in data:
            client.color = data['color']
        if 'logo' in data:
            client.logo = data['logo']
        db.session.commit()
        return jsonify(client.to_dict())

    @app.route('/api/v1/clients/<int:cid>', methods=['DELETE'])
    def delete_client(cid):
        client = db.get_or_404(Client, cid)
        db.session.delete(client)
        db.session.commit()
        return '', 204

    # ── Projects ─────────────────────────────────────────────────────────────

    @app.route('/api/v1/projects', methods=['GET'])
    def get_projects():
        client_id = request.args.get('client_id', type=int)
        q = Project.query
        if client_id:
            q = q.filter_by(client_id=client_id, active=True)
        return jsonify([p.to_dict() for p in q.order_by(Project.name).all()])

    @app.route('/api/v1/projects/all', methods=['GET'])
    def get_all_projects():
        """Dashboard list — includes tracked time so budgets can be shown."""
        client_id = request.args.get('client_id', type=int)
        q = Project.query
        if client_id:
            q = q.filter_by(client_id=client_id)
        tracked = dict(db.session.query(
            TimeLog.project_id, db.func.sum(TimeLog.duration_seconds)
        ).group_by(TimeLog.project_id).all())
        return jsonify([
            {**p.to_dict(), 'tracked_seconds': int(tracked.get(p.id) or 0)}
            for p in q.order_by(Project.name).all()
        ])

    def _budget(data):
        v = data.get('budget_hours')
        if v in (None, ''):
            return None
        try:
            v = float(v)
        except (TypeError, ValueError):
            abort(400, description='budget_hours must be a number')
        if v < 0:
            abort(400, description='budget_hours must not be negative')
        return v or None

    @app.route('/api/v1/projects', methods=['POST'])
    def create_project():
        data = request.get_json() or {}
        if not data.get('name', '').strip() or not data.get('client_id'):
            abort(400, description='name and client_id are required')
        project = Project(
            name=data['name'].strip(),
            client_id=int(data['client_id']),
            active=data.get('active', True),
            color=data.get('color', '#FF8000'),
            logo=data.get('logo'),
            budget_hours=_budget(data),
            led_style=_led_style(data.get('led_style')),
        )
        db.session.add(project)
        db.session.commit()
        return jsonify(project.to_dict()), 201

    @app.route('/api/v1/projects/<int:pid>', methods=['PUT'])
    def update_project(pid):
        project = db.get_or_404(Project, pid)
        data = request.get_json() or {}
        if 'name' in data:
            project.name = data['name'].strip()
        if 'active' in data:
            project.active = bool(data['active'])
        if 'client_id' in data:
            project.client_id = int(data['client_id'])
        if 'color' in data:
            project.color = data['color']
        if 'logo' in data:
            project.logo = data['logo']
        if 'budget_hours' in data:
            project.budget_hours = _budget(data)
        if 'led_style' in data:
            project.led_style = _led_style(data['led_style'])
        if 'completed' in data:
            val = bool(data['completed'])
            if val and not project.completed:
                project.completed = True
                project.active = False
                project.completed_at = datetime.utcnow()
            elif not val:
                project.completed = False
                project.completed_at = None
        db.session.commit()
        return jsonify(project.to_dict())

    @app.route('/api/v1/projects/<int:pid>/billing', methods=['GET'])
    def project_billing(pid):
        project = db.get_or_404(Project, pid)
        rows = db.session.query(
            App.id,
            App.name,
            App.icon,
            App.color,
            App.hourly_rate,
            db.func.sum(TimeLog.duration_seconds).label('seconds'),
        ).select_from(TimeLog).outerjoin(
            App, TimeLog.app_id == App.id
        ).filter(TimeLog.project_id == pid).group_by(
            App.id, App.name, App.icon, App.color, App.hourly_rate
        ).all()

        total_seconds, first_ts, last_ts = db.session.query(
            db.func.coalesce(db.func.sum(TimeLog.duration_seconds), 0),
            db.func.min(TimeLog.start_timestamp),
            db.func.max(TimeLog.start_timestamp),
        ).filter(TimeLog.project_id == pid).one()

        breakdown = []
        total_earnings = 0.0
        for r in rows:
            hours = (r.seconds or 0) / 3600.0
            earnings = round(hours * r.hourly_rate, 2) if r.hourly_rate else 0.0
            total_earnings += earnings
            breakdown.append({
                'app_id': r.id,
                'app_name': r.name or 'No app',
                'app_icon': r.icon or '–',
                'app_color': r.color or '#64748b',
                'hourly_rate': r.hourly_rate,
                'seconds': int(r.seconds or 0),
                'hours': round(hours, 2),
                'earnings': earnings,
            })

        return jsonify({
            'project_id': pid,
            'project_name': project.name,
            'client_name': project.client.name if project.client else None,
            'first_log': first_ts.isoformat() if first_ts else None,
            'last_log': last_ts.isoformat() if last_ts else None,
            'total_seconds': int(total_seconds or 0),
            'total_earnings': round(total_earnings, 2),
            'breakdown': breakdown,
        })

    @app.route('/api/v1/projects/<int:pid>', methods=['DELETE'])
    def delete_project(pid):
        project = db.get_or_404(Project, pid)
        db.session.delete(project)
        db.session.commit()
        return '', 204

    # ── Apps ─────────────────────────────────────────────────────────────────

    @app.route('/api/v1/apps', methods=['GET'])
    def get_apps():
        """Active apps only — used by ESP32."""
        apps = App.query.filter_by(active=True).order_by(App.category, App.name).all()
        return jsonify([a.to_dict() for a in apps])

    @app.route('/api/v1/apps/all', methods=['GET'])
    def get_all_apps():
        """All apps including inactive — used by dashboard."""
        apps = App.query.order_by(App.category, App.name).all()
        return jsonify([a.to_dict() for a in apps])

    @app.route('/api/v1/apps', methods=['POST'])
    def create_app_entry():
        data = request.get_json() or {}
        if not data.get('name', '').strip():
            abort(400, description='name is required')
        entry = App(
            name=data['name'].strip(),
            category=data.get('category', 'Other').strip(),
            icon=data.get('icon', '🖥️').strip(),
            color=data.get('color', '#FF8000'),
            hourly_rate=float(data['hourly_rate']) if data.get('hourly_rate') else None,
            logo=data.get('logo'),
            is_builtin=False,
        )
        db.session.add(entry)
        db.session.commit()
        return jsonify(entry.to_dict()), 201

    @app.route('/api/v1/apps/<int:aid>', methods=['PUT'])
    def update_app_entry(aid):
        entry = db.get_or_404(App, aid)
        data = request.get_json() or {}
        if 'active' in data:
            entry.active = bool(data['active'])
        if 'hourly_rate' in data:
            entry.hourly_rate = float(data['hourly_rate']) if data['hourly_rate'] else None
        if 'logo' in data:
            entry.logo = data['logo']
        if not entry.is_builtin:
            if 'name' in data:
                entry.name = data['name'].strip()
            if 'category' in data:
                entry.category = data['category'].strip()
            if 'icon' in data:
                entry.icon = data['icon'].strip()
            if 'color' in data:
                entry.color = data['color']
        db.session.commit()
        return jsonify(entry.to_dict())

    @app.route('/api/v1/apps/<int:aid>', methods=['DELETE'])
    def delete_app_entry(aid):
        entry = db.get_or_404(App, aid)
        if entry.is_builtin:
            abort(400, description='Built-in apps cannot be deleted. Deactivate them instead.')
        db.session.delete(entry)
        db.session.commit()
        return '', 204

    # ── Time Logs ─────────────────────────────────────────────────────────────

    @app.route('/api/v1/timelogs', methods=['GET'])
    def get_timelogs():
        client_id = request.args.get('client_id', type=int)
        project_id = request.args.get('project_id', type=int)
        app_id = request.args.get('app_id', type=int)
        from_date = request.args.get('from')
        to_date = request.args.get('to')

        q = TimeLog.query
        if client_id:
            q = q.filter_by(client_id=client_id)
        if project_id:
            q = q.filter_by(project_id=project_id)
        if app_id:
            q = q.filter_by(app_id=app_id)
        if from_date:
            q = q.filter(TimeLog.start_timestamp >= datetime.fromisoformat(from_date))
        if to_date:
            q = q.filter(TimeLog.start_timestamp < datetime.fromisoformat(to_date) + timedelta(days=1))

        logs = q.order_by(TimeLog.start_timestamp.desc()).all()
        return jsonify([l.to_dict() for l in logs])

    def _int(data, key, default=None):
        """data[key] as int; missing/empty gives default, junk gives 400."""
        v = data.get(key)
        if v is None or v == '':
            return default
        try:
            return int(v)
        except (TypeError, ValueError):
            abort(400, description=f'{key} must be an integer')

    def _timestamp(value):
        try:
            return datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        except ValueError:
            abort(400, description='start_timestamp must be an ISO 8601 date-time')

    @app.route('/api/v1/timelogs', methods=['POST'])
    def create_timelog():
        data = request.get_json(silent=True) or {}

        client = db.session.get(Client, _int(data, 'client_id', 0))
        if not client:
            abort(400, description=f"client {data.get('client_id')} not found")
        project = db.session.get(Project, _int(data, 'project_id', 0))
        if not project:
            abort(400, description=f"project {data.get('project_id')} not found")

        app_id = _int(data, 'app_id')
        app_entry = db.session.get(App, app_id) if app_id else None

        raw_ts = data.get('start_timestamp')
        start_ts = _timestamp(raw_ts) if raw_ts else datetime.utcnow()

        log = TimeLog(
            # Only an authenticated device (see require_login) is recorded;
            # a hardware_id in the body is ignored.
            device=g.get('device'),
            client_id=client.id,
            project_id=project.id,
            app=app_entry,
            start_timestamp=start_ts,
            duration_seconds=_int(data, 'duration_seconds', 0),
            notes=(data.get('notes') or '').strip() or None,
            status=data.get('status', 'completed'),
        )
        db.session.add(log)
        db.session.commit()
        return jsonify(log.to_dict()), 201

    @app.route('/api/v1/timelogs/<int:lid>', methods=['PUT'])
    def update_timelog(lid):
        log = db.get_or_404(TimeLog, lid)
        data = request.get_json() or {}
        if 'client_id' in data:
            log.client_id = _int(data, 'client_id')
        if 'project_id' in data:
            log.project_id = _int(data, 'project_id')
        if 'app_id' in data:
            log.app_id = _int(data, 'app_id') or None
        if 'duration_seconds' in data:
            log.duration_seconds = _int(data, 'duration_seconds', 0)
        if 'status' in data:
            log.status = data['status']
        if 'start_timestamp' in data:
            log.start_timestamp = _timestamp(data['start_timestamp'])
        if 'notes' in data:
            log.notes = (data['notes'] or '').strip() or None
        db.session.commit()
        return jsonify(log.to_dict())

    @app.route('/api/v1/timelogs/<int:lid>', methods=['DELETE'])
    def delete_timelog(lid):
        log = db.get_or_404(TimeLog, lid)
        db.session.delete(log)
        db.session.commit()
        return '', 204

    # ── Devices ───────────────────────────────────────────────────────────────

    @app.route('/api/v1/devices', methods=['GET'])
    def get_devices():
        devices = Device.query.order_by(Device.last_seen.desc()).all()
        return jsonify([d.to_dict() for d in devices])

    def _kick_device(hw_id):
        """Drop a device's live connection (it reconnects and re-authenticates)."""
        with _live_lock:
            ws = _device_sockets.pop(hw_id, None)
            _live_states.pop(hw_id, None)
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    @app.route('/api/v1/devices/<int:did>', methods=['PUT'])
    def update_device(did):
        """label: display name. approved: true accepts a pending device,
        false revokes it (token wiped, back to pending)."""
        device = db.get_or_404(Device, did)
        data = request.get_json() or {}
        if 'label' in data:
            device.label = (str(data['label'] or '').strip()[:200]) or None
        revoked = False
        if 'approved' in data:
            if data['approved']:
                if device.status == 'pending':
                    device.status = 'approved'
            else:
                revoked = device.status != 'pending'
                device.status = 'pending'
                device.token_hash = None
        db.session.commit()
        if revoked:
            _kick_device(device.hardware_id)
        return jsonify(device.to_dict())

    # Fields the firmware actually consumes when we push settings over the
    # WebSocket — kept in one place so the dashboard-only link flag and any
    # future helper fields can't accidentally leak to the device.
    _DEVICE_SETTING_KEYS = (
        'color',
        'colon_color',
        'clock_style',
        'demo',
        'brightness',
        'display_brightness',
        'sleep_timeout_sec',
        'sleep_on_idle',
        'language',
        'pomodoro_min',
        'break_min',
        'reminder_min',
        'night_start',
        'night_end',
        'night_brightness',
    )

    # Integer device settings: key -> (min, max). 0 disables pomodoro_min /
    # reminder_min; night mode is off while night_start == night_end.
    _DEVICE_INT_RANGES = {
        'pomodoro_min':     (0, 120),
        'break_min':        (1, 60),
        'reminder_min':     (0, 480),
        'night_start':      (0, 23),
        'night_end':        (0, 23),
        'night_brightness': (0, 255),
    }

    # UI languages the firmware ships string tables for (see
    # nextion-stopwatch/lang.cpp). Keep in sync when adding a translation.
    _DEVICE_LANGUAGES = ('en', 'de')

    @app.route('/api/v1/devices/<int:did>/settings', methods=['GET', 'PUT'])
    def device_settings(did):
        """Read or push LED + display settings to a device.

        Tracked fields:
          - color              clock / stopwatch digit colour ("#RRGGBB")
          - colon_color        the two blinking colon dots    ("#RRGGBB")
          - clock_style        LED digit style, see _LED_STYLE_RE ('' = plain)
          - demo               bool — showcase animation instead of the idle clock
          - colon_linked       when True the colon mirrors `color`
                                automatically; when False `colon_color`
                                is user-picked
          - brightness         0..255 (LED matrix brightness)
          - display_brightness 0..100 (% Nextion backlight; 0 = off)
          - sleep_timeout_sec  0..65535 (seconds, 0 disables auto-sleep)
          - sleep_on_idle      bool — also apply timeout from the idle screen
          - language           "en" | "de" — Nextion touch-screen UI language
          - pomodoro_min       0..120 focus block length (0 = off)
          - break_min          1..60  break length after each focus block
          - reminder_min       0..480 idle minutes before "forgot to start?" (0 = off)
          - night_start / night_end  0..23 hours; LEDs dim in between (equal = off)
          - night_brightness   0..255 LED brightness at night (0 = LEDs off)

        Settings are cached server-side so they survive both dashboard
        refreshes and brief device disconnects — when the device next sends a
        state message we resend the latest cached values. The dashboard-only
        `colon_linked` flag is stripped before pushing to the device.
        """
        device = db.get_or_404(Device, did)
        hw_id  = device.hardware_id

        if request.method == 'GET':
            with _live_lock:
                cached = _device_settings.get(hw_id, {})
                online = hw_id in _device_sockets
            return jsonify({
                'hardware_id':        hw_id,
                'color':              cached.get('color'),
                'colon_color':        cached.get('colon_color'),
                'colon_linked':       cached.get('colon_linked', True),
                'clock_style':        cached.get('clock_style', ''),
                'demo':               cached.get('demo', False),
                'brightness':         cached.get('brightness'),
                'display_brightness': cached.get('display_brightness'),
                'sleep_timeout_sec':  cached.get('sleep_timeout_sec'),
                'sleep_on_idle':      cached.get('sleep_on_idle', False),
                'language':           cached.get('language'),
                **{k: cached.get(k) for k in _DEVICE_INT_RANGES},
                'online':             online,
            })

        data = request.get_json() or {}
        update = {}

        def _check_hex(key, label):
            v = (data[key] or '').strip()
            if not (len(v) == 7 and v.startswith('#')):
                abort(400, description=f"{label} must be #RRGGBB")
            return v.upper()

        if 'color' in data:
            update['color'] = _check_hex('color', 'color')
        if 'colon_color' in data:
            update['colon_color'] = _check_hex('colon_color', 'colon_color')
        if 'colon_linked' in data:
            update['colon_linked'] = bool(data['colon_linked'])
        if 'clock_style' in data:
            update['clock_style'] = _led_style(data['clock_style'])
        if 'demo' in data:
            update['demo'] = bool(data['demo'])
        if 'brightness' in data:
            try:
                b = int(data['brightness'])
            except Exception:
                abort(400, description="brightness must be an integer")
            if b < 0 or b > 255:
                abort(400, description="brightness must be 0..255")
            update['brightness'] = b
        if 'display_brightness' in data:
            try:
                p = int(data['display_brightness'])
            except Exception:
                abort(400, description="display_brightness must be an integer")
            if p < 0 or p > 100:
                abort(400, description="display_brightness must be 0..100")
            update['display_brightness'] = p
        if 'sleep_timeout_sec' in data:
            try:
                s = int(data['sleep_timeout_sec'])
            except Exception:
                abort(400, description="sleep_timeout_sec must be an integer")
            if s < 0 or s > 65535:
                abort(400, description="sleep_timeout_sec must be 0..65535")
            update['sleep_timeout_sec'] = s
        if 'sleep_on_idle' in data:
            update['sleep_on_idle'] = bool(data['sleep_on_idle'])
        if 'language' in data:
            lang = str(data['language'] or '').strip().lower()
            if lang not in _DEVICE_LANGUAGES:
                abort(400, description=f"language must be one of {', '.join(_DEVICE_LANGUAGES)}")
            update['language'] = lang
        for key, (lo, hi) in _DEVICE_INT_RANGES.items():
            if key in data:
                try:
                    v = int(data[key])
                except (TypeError, ValueError):
                    abort(400, description=f"{key} must be an integer")
                if not lo <= v <= hi:
                    abort(400, description=f"{key} must be {lo}..{hi}")
                update[key] = v
        if not update:
            abort(400, description="nothing to update")

        with _live_lock:
            merged = {**_device_settings.get(hw_id, {}), **update}
            # Linking rule: if linked, colon mirrors the digit colour. If the
            # user explicitly set a colon_color in the same request, unlink so
            # we don't immediately stomp on their choice.
            if 'colon_color' in update and 'colon_linked' not in update:
                merged['colon_linked'] = False
            if merged.get('colon_linked', True) and merged.get('color'):
                merged['colon_color'] = merged['color']
            _device_settings[hw_id] = merged

        # The device payload never includes the dashboard-only link flag —
        # only the resolved keys the firmware actually reads.
        device_payload = {'type': 'settings'}
        for k in _DEVICE_SETTING_KEYS:
            if k in merged:
                device_payload[k] = merged[k]
        delivered = _send_to_device(hw_id, device_payload)
        return jsonify({
            'hardware_id': hw_id,
            **merged,
            'delivered':   delivered,
        })

    @app.route('/api/v1/devices/<int:did>/remote/touch', methods=['POST'])
    def device_remote_touch(did):
        """Forward a synthetic touch event to a connected device.

        Body: { "x": 0..399, "y": 0..239, "pressed": true|false (default true) }

        The device's UI layer treats it identically to a real Nextion touch.
        Returns {delivered: true|false} — `false` means the device is offline
        and the touch was dropped (we don't queue these).
        """
        device = db.get_or_404(Device, did)
        data = request.get_json() or {}
        try:
            x = int(data['x'])
            y = int(data['y'])
        except (KeyError, TypeError, ValueError):
            abort(400, description="x and y are required integers")
        if not (0 <= x < 400 and 0 <= y < 240):
            abort(400, description="x must be 0..399, y must be 0..239")
        pressed = bool(data.get('pressed', True))

        delivered = _send_to_device(device.hardware_id, {
            'type':    'remote_touch',
            'x':       x,
            'y':       y,
            'pressed': pressed,
        })
        return jsonify({'delivered': delivered})

    @app.route('/api/v1/devices/<int:did>', methods=['DELETE'])
    def delete_device(did):
        device = db.get_or_404(Device, did)
        db.session.delete(device)
        db.session.commit()
        _kick_device(device.hardware_id)   # its token died with the row
        return '', 204

    # ── Stats ─────────────────────────────────────────────────────────────────

    @app.route('/api/v1/stats', methods=['GET'])
    def get_stats():
        now = datetime.utcnow()
        week_start = (now - timedelta(days=now.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

        week_secs = db.session.query(
            db.func.coalesce(db.func.sum(TimeLog.duration_seconds), 0)
        ).filter(TimeLog.start_timestamp >= week_start).scalar()

        month_secs = db.session.query(
            db.func.coalesce(db.func.sum(TimeLog.duration_seconds), 0)
        ).filter(TimeLog.start_timestamp >= month_start).scalar()

        return jsonify({
            'clients': Client.query.count(),
            'active_clients': Client.query.filter_by(active=True).count(),
            'projects': Project.query.count(),
            'active_projects': Project.query.filter_by(active=True).count(),
            'apps': App.query.filter_by(active=True).count(),
            'timelogs': TimeLog.query.count(),
            'devices': Device.query.count(),
            'week_seconds': int(week_secs),
            'month_seconds': int(month_secs),
        })

    # ── Reports ───────────────────────────────────────────────────────────────

    def _report_filters(q, args):
        """Apply common date/client/project filters to a TimeLog query."""
        if args.get('client_id'):
            q = q.filter(TimeLog.client_id == int(args['client_id']))
        if args.get('project_id'):
            q = q.filter(TimeLog.project_id == int(args['project_id']))
        if args.get('from'):
            q = q.filter(TimeLog.start_timestamp >= datetime.fromisoformat(args['from']))
        if args.get('to'):
            q = q.filter(
                TimeLog.start_timestamp < datetime.fromisoformat(args['to']) + timedelta(days=1)
            )
        return q

    @app.route('/api/v1/reports/daily', methods=['GET'])
    def report_daily():
        q = db.session.query(
            db.func.date(TimeLog.start_timestamp).label('day'),
            db.func.sum(TimeLog.duration_seconds).label('seconds'),
        )
        q = _report_filters(q, request.args)
        rows = q.group_by('day').order_by('day').all()
        return jsonify([{'date': r.day, 'seconds': int(r.seconds)} for r in rows])

    @app.route('/api/v1/reports/by-client', methods=['GET'])
    def report_by_client():
        earnings_col = db.func.sum(
            TimeLog.duration_seconds * db.func.coalesce(App.hourly_rate, 0.0) / 3600.0
        ).label('earnings')
        q = db.session.query(
            Client.id,
            Client.name,
            Client.color,
            db.func.sum(TimeLog.duration_seconds).label('seconds'),
            earnings_col,
        ).join(TimeLog, TimeLog.client_id == Client.id
        ).outerjoin(App, TimeLog.app_id == App.id)
        q = _report_filters(q, request.args)
        rows = q.group_by(Client.id).order_by(db.desc('seconds')).all()
        return jsonify([
            {'id': r.id, 'name': r.name, 'color': r.color, 'seconds': int(r.seconds),
             'earnings': round(float(r.earnings or 0), 2)}
            for r in rows
        ])

    @app.route('/api/v1/reports/by-project', methods=['GET'])
    def report_by_project():
        earnings_col = db.func.sum(
            TimeLog.duration_seconds * db.func.coalesce(App.hourly_rate, 0.0) / 3600.0
        ).label('earnings')
        q = db.session.query(
            Project.id,
            Project.name,
            Project.color,
            Project.completed,
            Client.name.label('client_name'),
            db.func.sum(TimeLog.duration_seconds).label('seconds'),
            earnings_col,
        ).join(TimeLog, TimeLog.project_id == Project.id
        ).join(Client, Client.id == Project.client_id
        ).outerjoin(App, TimeLog.app_id == App.id)
        q = _report_filters(q, request.args)
        rows = q.group_by(Project.id).order_by(db.desc('seconds')).all()
        return jsonify([
            {
                'id': r.id, 'name': r.name, 'color': r.color, 'completed': r.completed,
                'client_name': r.client_name, 'seconds': int(r.seconds),
                'earnings': round(float(r.earnings or 0), 2),
            }
            for r in rows
        ])

    @app.route('/api/v1/reports/by-app', methods=['GET'])
    def report_by_app():
        q = db.session.query(
            App.id,
            App.name,
            App.icon,
            App.color,
            App.category,
            db.func.sum(TimeLog.duration_seconds).label('seconds'),
        ).join(TimeLog, TimeLog.app_id == App.id)
        q = _report_filters(q, request.args)
        rows = q.group_by(App.id).order_by(db.desc('seconds')).all()
        return jsonify([
            {
                'id': r.id, 'name': r.name, 'icon': r.icon,
                'color': r.color, 'category': r.category, 'seconds': int(r.seconds),
            }
            for r in rows
        ])

    # ── Live state (REST snapshot + WebSocket stream) ────────────────────────

    @app.route('/api/v1/live', methods=['GET'])
    def live_snapshot():
        """Plain HTTP snapshot of every device's current state. Useful for
        cold-start renders on the dashboard before its WS connection lands.
        """
        with _live_lock:
            return jsonify(list(_live_states.values()))

    @sock.route('/api/v1/ws')
    def ws_handler(ws):
        """Bidirectional channel.

        Devices push:
            { "type": "state", "hardware_id": "...", ...all-fields... }
        Dashboards push once on connect:
            { "type": "subscribe" }

        Server pushes to dashboards:
            { "type": "device_state", ...same shape as device push... }

        Devices authenticate in the handshake (X-Device-Id + X-Device-Token
        headers). A bad token gets {"type": "auth", "status": "revoked"} and
        the socket is closed, which tells the firmware to sign up again.
        """
        role = None
        device_hw = None
        if request.headers.get('X-Device-Id'):
            dev = _device_from_token()
            if dev is None:
                try:
                    ws.send(json.dumps({'type': 'auth', 'status': 'revoked'}))
                except Exception:
                    pass
                return
            device_hw = dev.hardware_id
        try:
            while True:
                raw = ws.receive(timeout=120)
                if raw is None:
                    break
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue

                mtype = msg.get('type')

                if mtype == 'state':
                    if not device_hw:
                        continue   # unauthenticated (e.g. old firmware) — ignore
                    hw_id = device_hw
                    msg['hardware_id'] = hw_id
                    first_msg = (role is None)
                    role = 'device'

                    msg['received_at'] = datetime.utcnow().isoformat() + 'Z'
                    msg['type'] = 'device_state'
                    cached_settings = None
                    with _live_lock:
                        _live_states[hw_id] = msg
                        _device_sockets[hw_id] = ws
                        # The device reports the language it is actually
                        # showing (the user may have switched it on the touch
                        # screen). Fold it into the cache before the reconnect
                        # re-push below reads it, so a stale server value never
                        # overrides an on-device choice.
                        lang = msg.get('language')
                        if lang in _DEVICE_LANGUAGES:
                            _device_settings.setdefault(hw_id, {})['language'] = lang
                        cached_settings = _device_settings.get(hw_id)

                    # Keep the existing "Online" indicator working — same
                    # last_seen field the dashboard polls.
                    device = Device.query.filter_by(hardware_id=hw_id).first()
                    if not device or device.status == 'pending':
                        break   # deleted or revoked since the handshake
                    device.last_seen = datetime.utcnow()
                    try:
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
                    _broadcast(json.dumps(msg))

                    # If the dashboard pushed settings while this device was
                    # offline, deliver them the moment it comes back. Strip
                    # the dashboard-only `colon_linked` field — the firmware
                    # only handles resolved colours and brightness.
                    if first_msg and cached_settings:
                        payload = {'type': 'settings'}
                        for k in _DEVICE_SETTING_KEYS:
                            if k in cached_settings:
                                payload[k] = cached_settings[k]
                        try:
                            ws.send(json.dumps(payload))
                        except Exception:
                            pass

                elif mtype == 'subscribe':
                    if device_hw or not _logged_in():
                        break   # devices never see other devices' state
                    role = 'subscriber'
                    with _live_lock:
                        _live_subscribers.add(ws)
                        snapshot = list(_live_states.values())
                    # Replay current snapshot so the new client has every
                    # active device immediately.
                    for s in snapshot:
                        try:
                            ws.send(json.dumps(s))
                        except Exception:
                            break
        finally:
            if role == 'subscriber':
                with _live_lock:
                    _live_subscribers.discard(ws)
            if role == 'device' and device_hw:
                with _live_lock:
                    if _device_sockets.get(device_hw) is ws:
                        _device_sockets.pop(device_hw, None)

    # ── SPA fallback ──────────────────────────────────────────────────────────

    @app.route('/', defaults={'path': ''})
    @app.route('/<path:path>')
    def serve_spa(path):
        if path.startswith('api/'):
            abort(404)
        target = os.path.join(static_dir, path)
        if path and os.path.isfile(target):
            return send_from_directory(static_dir, path)
        index = os.path.join(static_dir, 'index.html')
        if not os.path.exists(index):
            return jsonify({'status': 'api running, dashboard not built yet'}), 200
        return send_from_directory(static_dir, 'index.html')

    # ── Error handlers ────────────────────────────────────────────────────────

    @app.errorhandler(400)
    def bad_request(e):
        return jsonify({'error': str(e.description)}), 400

    @app.errorhandler(401)
    def unauthorized(e):
        return jsonify({'error': 'login required'}), 401

    @app.errorhandler(413)
    def too_large(e):
        return jsonify({'error': 'file is too large (max 64 MB)'}), 413

    @app.errorhandler(404)
    def not_found(e):
        return jsonify({'error': 'not found'}), 404

    @app.errorhandler(500)
    def server_error(e):
        return jsonify({'error': 'internal server error'}), 500

    return app


if __name__ == '__main__':
    app = create_app()
    # Same certificate as the service when install.sh has made one.
    tls = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'instance', 'tls')
    crt, key = os.path.join(tls, 'server.crt'), os.path.join(tls, 'server.key')
    app.run(debug=True, host='0.0.0.0', port=5000,
            ssl_context=(crt, key) if os.path.exists(crt) else None)
