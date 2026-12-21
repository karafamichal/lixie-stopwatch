"""Smoke test for the backend API.

Runs against a throw-away copy of the backend in a temp dir, so it never
touches the real instance/lixie.db:

    python test_app.py
"""
import io
import os
import shutil
import sys
import tempfile

here = os.path.dirname(os.path.abspath(__file__))
tmp = tempfile.mkdtemp()
for f in ('app.py', 'models.py'):
    shutil.copy(os.path.join(here, f), tmp)
sys.path.insert(0, tmp)

from app import create_app  # noqa: E402


def main():
    c = create_app().test_client()

    # Open until a password is set.
    assert c.get('/api/v1/auth').json == {'enabled': False, 'authenticated': True}
    cl = c.post('/api/v1/clients', json={'name': 'Acme'}).json

    # Budget + tracked time.
    p = c.post('/api/v1/projects', json={'name': 'Site', 'client_id': cl['id'], 'budget_hours': 10}).json
    assert p['budget_hours'] == 10
    assert c.post('/api/v1/timelogs', json={'client_id': 'x', 'project_id': p['id']}).status_code == 400
    assert c.post('/api/v1/timelogs', json={'client_id': cl['id'], 'project_id': p['id'],
                                            'start_timestamp': 'yesterday'}).status_code == 400

    assert c.get('/api/v1/tls').json is None   # no certificate issued here

    # Device sign-up: wrong key, pending, accept, token, lock, revoke.
    key = c.get('/api/v1/device-key').json['key']
    hdr = {'X-Device-Id': 'lixie-aabbccddeeff', 'X-Device-Mac': 'AA:BB:CC:DD:EE:FF', 'X-Device-Fw': '3.0.0',
           'X-Device-Ssid': 'Kancelária'.encode().decode('latin-1')}   # UTF-8 bytes, as the ESP sends them
    assert c.post('/api/v1/devices/enroll', headers={**hdr, 'X-Device-Key': 'nope'}).status_code == 403
    r = c.post('/api/v1/devices/enroll', headers={**hdr, 'X-Device-Key': key})
    assert r.status_code == 202 and r.json['status'] == 'pending'
    dev = c.get('/api/v1/devices').json[0]
    assert dev['status'] == 'pending' and dev['mac'] == 'AA:BB:CC:DD:EE:FF' and dev['fw'] == '3.0.0'
    assert dev['ssid'] == 'Kancelária', dev
    assert c.get('/api/v1/clients', headers=hdr).status_code == 401
    assert c.put(f"/api/v1/devices/{dev['id']}", json={'approved': True, 'label': 'Desk'}).json['status'] == 'approved'
    token = c.post('/api/v1/devices/enroll', headers={**hdr, 'X-Device-Key': key}).json['token']
    dh = {**hdr, 'X-Device-Token': token}
    assert c.get('/api/v1/clients', headers=dh).status_code == 200
    assert c.get('/api/v1/stats', headers=dh).status_code == 401   # no dashboard rights
    assert c.post('/api/v1/devices/enroll', headers={**hdr, 'X-Device-Key': key}).status_code == 409
    r = c.post('/api/v1/timelogs', headers=dh, json={'client_id': cl['id'], 'project_id': p['id'],
                                                    'duration_seconds': 5400, 'hardware_id': 'spoof'})
    assert r.status_code == 201 and r.json['hardware_id'] == 'lixie-aabbccddeeff', r.json
    assert c.get('/api/v1/devices').json[0]['status'] == 'active'
    # A new key keeps accepted devices working but refuses the old one.
    new_key = c.put('/api/v1/device-key', json={}).json['key']
    assert new_key != key and c.get('/api/v1/clients', headers=dh).status_code == 200
    assert c.post('/api/v1/devices/enroll', headers={'X-Device-Id': 'x', 'X-Device-Key': key}).status_code == 403
    assert c.put('/api/v1/device-key', json={'key': 'short'}).status_code == 400
    assert c.put('/api/v1/device-key', json={'key': key}).json['key'] == key

    row = c.get('/api/v1/projects/all').json[0]
    assert row['tracked_seconds'] == 5400, row
    bill = c.get(f"/api/v1/projects/{p['id']}/billing").json
    assert bill['client_name'] == 'Acme' and bill['total_seconds'] == 5400 and bill['first_log']
    assert c.put(f"/api/v1/projects/{p['id']}", json={'budget_hours': -1}).status_code == 400
    assert c.put(f"/api/v1/projects/{p['id']}", json={'budget_hours': ''}).json['budget_hours'] is None

    # Device settings validation.
    dev = c.get('/api/v1/devices').json[0]
    r = c.put(f"/api/v1/devices/{dev['id']}/settings", json={'pomodoro_min': 25, 'night_start': 22, 'night_end': 6})
    assert r.status_code == 200 and r.json['pomodoro_min'] == 25 and r.json['delivered'] is False
    assert c.put(f"/api/v1/devices/{dev['id']}/settings", json={'night_start': 24}).status_code == 400
    assert c.get(f"/api/v1/devices/{dev['id']}/settings").json['night_end'] == 6

    # LED styles: per-digit, cycle, validation, demo flag.
    six = ','.join(['#ff0000'] * 6)
    r = c.put(f"/api/v1/devices/{dev['id']}/settings", json={'clock_style': 'd:' + six, 'demo': True}).json
    assert r['clock_style'] == 'd:' + six.upper() and r['demo'] is True, r
    for bad in ('d:#FF0000', 'c:10:#FF0000', 'c:0:#FF0000,#00FF00', 'c:9999:#FF0000,#00FF00', 'x', 'd:' + six + ',#FF0000'):
        assert c.put(f"/api/v1/devices/{dev['id']}/settings", json={'clock_style': bad}).status_code == 400, bad
    st = c.put(f"/api/v1/projects/{p['id']}", json={'led_style': 'c:30:#FF0000,#00FF00,#0000FF'}).json
    assert st['led_style'] == 'c:30:#FF0000,#00FF00,#0000FF'
    assert c.put(f"/api/v1/projects/{p['id']}", json={'led_style': ''}).json['led_style'] == ''

    # Currency.
    assert c.put('/api/v1/settings', json={'currency': 'usd'}).json['currency'] == 'USD'
    assert c.put('/api/v1/settings', json={'currency': 'dollars'}).status_code == 400

    # Backup, change something, restore.
    backup = c.get('/api/v1/backup')
    assert backup.status_code == 200 and backup.data.startswith(b'SQLite format 3')
    c.post('/api/v1/clients', json={'name': 'Temp'})
    assert len(c.get('/api/v1/clients').json) == 2
    r = c.post('/api/v1/backup', data={'file': (io.BytesIO(backup.data), 'b.db')},
               content_type='multipart/form-data')
    assert r.status_code == 200, r.json
    assert [x['name'] for x in c.get('/api/v1/clients').json] == ['Acme']
    bad = c.post('/api/v1/backup', data={'file': (io.BytesIO(b'hello'), 'b.db')},
                 content_type='multipart/form-data')
    assert bad.status_code == 400

    # Firmware upload + tokenised download.
    assert c.post('/api/v1/firmware', data={'file': (io.BytesIO(b'nope'), 'x.bin')},
                  content_type='multipart/form-data').status_code == 400
    bootloader = b'\xe9' + b'\x00' * 31 + b'\x50\x00\x00\x00' + b'\x00' * 988
    assert c.post('/api/v1/firmware', data={'file': (io.BytesIO(bootloader), 'x.bootloader.bin')},
                  content_type='multipart/form-data').status_code == 400
    img = b'\xe9' + b'\x00' * 31 + b'\x32\x54\xcd\xab' + b'\x00' * 988
    info = c.post('/api/v1/firmware', data={'file': (io.BytesIO(img), 'fw.bin')},
                  content_type='multipart/form-data').json
    assert info['size'] == 1024
    assert c.get('/api/v1/firmware/wrong.bin').status_code == 404

    # Password on: dashboard endpoints lock, accepted devices keep working.
    assert c.put('/api/v1/auth/password', json={'new': '123'}).status_code == 400
    assert c.put('/api/v1/auth/password', json={'new': 'secret1'}).json['enabled'] is True
    c.post('/api/v1/auth/logout')
    assert c.get('/api/v1/stats').status_code == 401
    assert c.get('/api/v1/backup').status_code == 401
    assert c.get('/api/v1/device-key').status_code == 401
    assert c.get('/api/v1/clients').status_code == 401
    assert c.get('/api/v1/clients', headers=dh).status_code == 200   # ESP32 picker
    assert c.post('/api/v1/auth/login', json={'password': 'wrong'}).status_code == 401
    assert c.post('/api/v1/auth/login', json={'password': 'secret1'}).json['authenticated']
    assert c.get('/api/v1/stats').status_code == 200
    # Changing the password needs the current one; empty new removes it.
    assert c.put('/api/v1/auth/password', json={'current': 'x', 'new': ''}).status_code == 400
    assert c.put('/api/v1/auth/password', json={'current': 'secret1', 'new': ''}).json['enabled'] is False

    # Revoking wipes the token: the device is back to pending and locked out.
    assert c.put(f"/api/v1/devices/{dev['id']}", json={'approved': False}).json['status'] == 'pending'
    assert c.get('/api/v1/clients', headers=dh).status_code == 401
    assert c.post('/api/v1/devices/enroll', headers={**hdr, 'X-Device-Key': key}).status_code == 202

    print('all backend checks passed')


if __name__ == '__main__':
    try:
        main()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
