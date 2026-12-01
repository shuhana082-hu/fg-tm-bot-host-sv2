"""FG TM BOT HOST - script runner (Python and PHP bots).

Stateless: every request carries the bot files, runs the entry script once for a
single Telegram update, and returns logs plus any changed data files.
Each run uses its own temporary folder and its own unprivileged user id.
"""
import hashlib, hmac, html, json, os, queue, re, resource, shutil, subprocess, tempfile, threading, time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

KEY = os.environ.get('RUNNER_KEY', '')
PORT = int(os.environ.get('PORT', '10000'))
SLOTS = int(os.environ.get('RUNNER_SLOTS', '6'))
TIMEOUT = int(os.environ.get('RUNNER_TIMEOUT', '20'))
WORK = os.environ.get('RUNNER_WORK', '/work')
MAX_BODY = 6 * 1024 * 1024
DATA_EXT = ('.json', '.txt', '.csv', '.md')
ENTRY = {'bot.py': ['python3', '-u', 'bot.py'], 'bot.php': ['php-cgi', '-q', 'bot.php']}
IS_ROOT = os.geteuid() == 0
slots = queue.Queue()
for i in range(SLOTS):
    slots.put(i)


ADMIN_PASS = os.environ.get('ADMIN_PASS', '')
STATE_FILE = os.environ.get('RUNNER_STATE', '/data/state.json')
ENV_BLOCKED = {x.strip().lower() for x in os.environ.get('BLOCKED_SITES', '').split(',') if x.strip()}
STARTED = time.time()
LOCK = threading.Lock()
STATE = {'sites': {}, 'blocked': []}     # sites: name -> stats, blocked: runtime block list
FAILS = {}                                # ip -> [timestamps] of failed panel logins
_last_save = [0.0]


def load_state():
    try:
        with open(STATE_FILE, encoding='utf-8') as f:
            d = json.load(f)
        if isinstance(d.get('sites'), dict) and isinstance(d.get('blocked'), list):
            STATE.update(sites=d['sites'], blocked=[str(x) for x in d['blocked']][:500])
    except Exception:
        pass


def save_state(force=False):
    if not force and time.time() - _last_save[0] < 10:
        return
    _last_save[0] = time.time()
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        tmp = STATE_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(STATE, f)
        os.replace(tmp, STATE_FILE)
    except Exception:
        pass   # no writable disk: state lives in memory only


def site_name(raw):
    raw = (raw or '').strip().lower()
    raw = re.sub(r'^[a-z]+://', '', raw).split('/')[0][:100]
    return raw if re.fullmatch(r'[a-z0-9.\-:]{1,100}', raw or '') else 'unknown'


def is_blocked(name):
    return name in ENV_BLOCKED or name in STATE['blocked']


def note_site(name, bot_id, ip, bad):
    with LOCK:
        st = STATE['sites'].setdefault(name, {'first': int(time.time()), 'last': 0, 'requests': 0, 'errors': 0, 'blocked_hits': 0, 'bots': [], 'ip': ''})
        st['last'] = int(time.time())
        st['requests'] += 1
        st['ip'] = ip[:60]
        if bad:
            st['errors'] += 1
        if bot_id and bot_id not in st['bots'] and len(st['bots']) < 500:
            st['bots'].append(bot_id)
        if len(STATE['sites']) > 300:
            for k in sorted(STATE['sites'], key=lambda k: STATE['sites'][k]['last'])[:50]:
                STATE['sites'].pop(k, None)
        save_state()


def note_blocked(name):
    with LOCK:
        st = STATE['sites'].setdefault(name, {'first': int(time.time()), 'last': 0, 'requests': 0, 'errors': 0, 'blocked_hits': 0, 'bots': [], 'ip': ''})
        st['blocked_hits'] = st.get('blocked_hits', 0) + 1
        st['last'] = int(time.time())
        save_state()


# ---- panel session helpers ----
def _secret():
    return hashlib.sha256(('fgtm-panel|' + ADMIN_PASS + '|' + KEY).encode()).digest()


def make_session():
    exp = str(int(time.time()) + 8 * 3600)
    return exp + '.' + hmac.new(_secret(), exp.encode(), 'sha256').hexdigest()


def check_session(val):
    try:
        exp, sig = val.split('.', 1)
        return int(exp) > time.time() and hmac.compare_digest(sig, hmac.new(_secret(), exp.encode(), 'sha256').hexdigest())
    except Exception:
        return False


def csrf_for(val):
    return hmac.new(_secret(), ('csrf|' + val).encode(), 'sha256').hexdigest()[:32]


PAGE_CSS = """
*{box-sizing:border-box}body{margin:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:#f4f5f8;color:#14161f}
.top{background:#14161f;color:#fff;padding:14px 16px;display:flex;justify-content:space-between;align-items:center;gap:10px}
.top b{font-size:17px;letter-spacing:.3px}.top b span{color:#ef4444}
.wrap{max-width:980px;margin:0 auto;padding:16px}
.card{background:#fff;border:1px solid #e3e5ec;border-radius:14px;padding:16px;margin-bottom:14px}
h2{margin:0 0 12px;font-size:18px}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px}
.stat{background:#f4f5f8;border-radius:10px;padding:10px 12px}.stat small{display:block;color:#6b7080}.stat b{font-size:20px}
table{width:100%;border-collapse:collapse;font-size:14px}th,td{text-align:left;padding:9px 8px;border-bottom:1px solid #eceef3;vertical-align:middle}
th{color:#6b7080;font-weight:600;font-size:12px;text-transform:uppercase}.scroll{overflow-x:auto}
.badge{display:inline-block;padding:3px 10px;border-radius:99px;font-size:12px;font-weight:700}
.ok{background:#dcfce7;color:#166534}.bad{background:#fee2e2;color:#991b1b}.warn{background:#fef3c7;color:#92400e}
button,input[type=text],input[type=password]{font:inherit;border-radius:10px;border:1px solid #cfd2dc;padding:10px 12px}
input[type=text],input[type=password]{width:100%}
button{cursor:pointer;background:#dc2626;color:#fff;border-color:#dc2626;font-weight:600}button.soft{background:#fff;color:#14161f;border-color:#cfd2dc}
.row{display:flex;gap:8px}.muted{color:#6b7080;font-size:13px}.login{max-width:380px;margin:12vh auto 0}
@media(max-width:640px){th:nth-child(4),td:nth-child(4),th:nth-child(5),td:nth-child(5),th:nth-child(7),td:nth-child(7){display:none}}
.err{background:#fee2e2;color:#991b1b;border-radius:10px;padding:10px 12px;margin-bottom:12px}
"""


def page(title, body):
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta name="robots" content="noindex,nofollow"><title>%s</title><style>%s</style></head><body>%s</body></html>' % (html.escape(title), PAGE_CSS, body))


def ago(ts):
    if not ts:
        return 'never'
    d = int(time.time()) - int(ts)
    if d < 60: return '%ds ago' % d
    if d < 3600: return '%dm ago' % (d // 60)
    if d < 86400: return '%dh ago' % (d // 3600)
    return '%dd ago' % (d // 86400)


def login_page(msg=''):
    err = '<div class="err">%s</div>' % html.escape(msg) if msg else ''
    return page('Server web check', '<div class="wrap"><div class="card login"><h2>Server web check</h2><p class="muted">Enter the access password.</p>%s'
                '<form method="post" action="/server-web-check/login"><p><input type="password" name="password" placeholder="Password" autocomplete="current-password" required></p>'
                '<button type="submit" style="width:100%%">Sign in</button></form></div></div>' % err)


def dashboard_page(sess):
    tok = csrf_for(sess)
    with LOCK:
        sites = {k: dict(v) for k, v in STATE['sites'].items()}
        blocked = set(STATE['blocked'])
    names = sorted(set(sites) | blocked | ENV_BLOCKED, key=lambda n: -(sites.get(n, {}).get('last', 0)))
    rows = ''
    for n in names:
        st = sites.get(n, {})
        perm = n in ENV_BLOCKED
        is_b = perm or n in blocked
        status = '<span class="badge bad">Blocked</span>' if is_b else '<span class="badge ok">Active</span>'
        if is_b:
            act = '<span class="muted">Permanent (Render variable)</span>' if perm else (
                '<form method="post" action="/server-web-check/action"><input type="hidden" name="csrf" value="%s"><input type="hidden" name="site" value="%s">'
                '<input type="hidden" name="do" value="unblock"><button class="soft" type="submit">Unblock</button></form>' % (tok, html.escape(n, True)))
        else:
            act = ('<form method="post" action="/server-web-check/action"><input type="hidden" name="csrf" value="%s"><input type="hidden" name="site" value="%s">'
                   '<input type="hidden" name="do" value="block"><button type="submit">Block</button></form>' % (tok, html.escape(n, True)))
        rows += ('<tr><td><b>%s</b></td><td>%s</td><td>%d</td><td>%d</td><td>%d</td><td>%s</td><td>%s</td><td>%s</td></tr>' % (
            html.escape(n), status, st.get('requests', 0), st.get('errors', 0), len(st.get('bots', [])),
            ago(st.get('last')), html.escape(st.get('ip', '') or '-'), act))
    if not rows:
        rows = '<tr><td colspan="8" class="muted">No website has used this server yet.</td></tr>'
    total = sum(v.get('requests', 0) for v in sites.values())
    up = int(time.time() - STARTED)
    persist = 'saved on the server disk, cleared when Render restarts or redeploys unless a Render Disk is attached at /data'
    body = ('<div class="top"><b>FG TM <span>RUNNER</span> - Server web check</b>'
            '<form method="post" action="/server-web-check/logout"><button class="soft" type="submit">Sign out</button></form></div><div class="wrap">'
            '<div class="card"><div class="stats">'
            '<div class="stat"><small>Websites</small><b>%d</b></div><div class="stat"><small>Total runs</small><b>%d</b></div>'
            '<div class="stat"><small>Blocked</small><b>%d</b></div><div class="stat"><small>Free slots</small><b>%d / %d</b></div>'
            '<div class="stat"><small>Uptime</small><b>%dh %dm</b></div></div>'
            '<p class="muted" style="margin:10px 0 0">Block list storage: %s. To make a block permanent, add the site name to the BLOCKED_SITES variable in Render.</p></div>'
            '<div class="card"><h2>Websites using this server</h2><div class="scroll"><table><thead><tr><th>Website</th><th>Status</th><th>Runs</th><th>Errors</th><th>Bots</th><th>Last used</th><th>Last IP</th><th>Action</th></tr></thead><tbody>%s</tbody></table></div></div>'
            '<div class="card"><h2>Block a website by name</h2><form method="post" action="/server-web-check/action"><input type="hidden" name="csrf" value="%s"><input type="hidden" name="do" value="block">'
            '<div class="row"><input type="text" name="site" placeholder="example.pages.dev" required><button type="submit">Block</button></div></form>'
            '<p class="muted">A blocked website gets an error and its bots stop running on this server. Blocking matches the name the website reports. '
            'To cut off a website completely, change RUNNER_KEY.</p></div></div>') % (
        len(names), total, len(blocked | ENV_BLOCKED), slots.qsize(), SLOTS, up // 3600, (up % 3600) // 60, persist, rows, tok)
    return page('Server web check', body)


FGTM_PY = '''"""Helper available to Python bots: from fgtm import update, token, send, call"""
import json, os, sys, urllib.request
update = json.loads(os.environ.get("FGTM_UPDATE") or "{}")
token = os.environ.get("BOT_TOKEN", "")
_base = os.environ.get("TG_API_BASE", "https://api.telegram.org")
def call(method, **params):
    req = urllib.request.Request(f"{_base}/bot{token}/{method}", data=json.dumps(params).encode(), headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode())
def send(chat_id, text, **extra):
    return call("sendMessage", chat_id=chat_id, text=text, **extra)
'''


def clip(s, n):
    s = s if isinstance(s, str) else s.decode('utf-8', 'replace')
    return s if len(s) <= n else s[:n] + '\n...[cut]'


def safe_rel(p):
    return (isinstance(p, str) and p and not p.startswith('/') and '..' not in p.split('/')
            and '\\' not in p and '\0' not in p and len(p) <= 120)


def run_job(job, slot):
    uid = 20000 + slot
    d = tempfile.mkdtemp(dir=WORK)
    try:
        before = {}
        for rel, content in (job.get('files') or {}).items():
            if not safe_rel(rel) or not isinstance(content, str):
                continue
            full = os.path.join(d, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, 'w', encoding='utf-8') as f:
                f.write(content)
            before[rel] = hashlib.sha256(content.encode()).hexdigest()
        with open(os.path.join(d, 'fgtm.py'), 'w') as f:
            f.write(FGTM_PY)
        entry = job['entry']
        upd = json.dumps(job.get('update') or {})
        if IS_ROOT:
            for root, dirs, fs in os.walk(d):
                os.chown(root, uid, uid)
                os.chmod(root, 0o700)
                for n in fs:
                    os.chown(os.path.join(root, n), uid, uid)

        env = {
            'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': d, 'TMPDIR': d, 'LANG': 'C.UTF-8',
            'BOT_TOKEN': job['token'], 'BOT_ID': str(job.get('bot_id', '')),
            'FGTM_UPDATE': upd if len(upd) < 100000 else '{}',
            'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONPATH': d,
        }
        if os.environ.get('TG_API_BASE'):
            env['TG_API_BASE'] = os.environ['TG_API_BASE']
        if entry.endswith('.php'):
            env.update({'REQUEST_METHOD': 'POST', 'CONTENT_TYPE': 'application/json', 'CONTENT_LENGTH': str(len(upd.encode())),
                        'SCRIPT_FILENAME': os.path.join(d, entry), 'SCRIPT_NAME': '/' + entry, 'REDIRECT_STATUS': '1',
                        'SERVER_PROTOCOL': 'HTTP/1.1', 'REQUEST_URI': '/' + entry})

        def limits():
            if IS_ROOT:
                os.setgroups([])
                os.setgid(uid)
                os.setuid(uid)
            resource.setrlimit(resource.RLIMIT_CPU, (TIMEOUT, TIMEOUT))
            resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024, 768 * 1024 * 1024))
            resource.setrlimit(resource.RLIMIT_FSIZE, (5 * 1024 * 1024, 5 * 1024 * 1024))
            resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
            resource.setrlimit(resource.RLIMIT_NPROC, (64, 64))

        t0 = time.time()
        p = subprocess.Popen(ENTRY[entry], cwd=d, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, preexec_fn=limits, start_new_session=True)
        timed_out = False
        try:
            out, err = p.communicate(upd.encode(), timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(p.pid, 9)
            except Exception:
                pass
            out, err = p.communicate()
        # kill any leftovers of this run
        try:
            os.killpg(p.pid, 9)
        except Exception:
            pass

        if entry.endswith('.php') and b'\r\n\r\n' in out[:400] and out.lower().startswith((b'content-type', b'x-powered-by', b'status:')):
            out = out.split(b'\r\n\r\n', 1)[1]
        changed = {}
        total = 0
        for root, dirs, fs in os.walk(d):
            for n in fs:
                full = os.path.join(root, n)
                rel = os.path.relpath(full, d)
                if rel == 'fgtm.py' or rel.startswith('__pycache__') or not rel.lower().endswith(DATA_EXT):
                    continue
                try:
                    if os.path.islink(full) or os.path.getsize(full) > 200 * 1024:
                        continue
                    with open(full, 'r', encoding='utf-8') as f:
                        c = f.read()
                except Exception:
                    continue
                if before.get(rel) != hashlib.sha256(c.encode()).hexdigest():
                    total += len(c)
                    if len(changed) < 20 and total < 1024 * 1024:
                        changed[rel] = c
        return {'ok': True, 'exit': -9 if timed_out else p.returncode, 'timed_out': timed_out,
                'stdout': clip(out, 3000), 'stderr': clip(err, 3000), 'files': changed, 'ms': int((time.time() - t0) * 1000)}
    finally:
        shutil.rmtree(d, ignore_errors=True)


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('content-type', 'application/json')
        self.send_header('content-length', str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def send_html(self, code, text, cookie=None, redirect=None):
        b = text.encode('utf-8')
        self.send_response(code)
        self.send_header('content-type', 'text/html; charset=utf-8')
        self.send_header('content-length', str(len(b)))
        self.send_header('cache-control', 'no-store')
        self.send_header('x-content-type-options', 'nosniff')
        self.send_header('x-frame-options', 'DENY')
        self.send_header('referrer-policy', 'no-referrer')
        self.send_header('content-security-policy', "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        if cookie:
            self.send_header('set-cookie', cookie)
        if redirect:
            self.send_header('location', redirect)
        self.end_headers()
        self.wfile.write(b)

    def session(self):
        c = SimpleCookie(self.headers.get('cookie', ''))
        v = c.get('fgtm_panel')
        return v.value if v and check_session(v.value) else None

    def cookie_attrs(self):
        return 'Path=/server-web-check; HttpOnly; SameSite=Strict' + ('; Secure' if self.headers.get('x-forwarded-proto', '') == 'https' else '')

    def client_ip(self):
        return (self.headers.get('x-forwarded-for', '').split(',')[0].strip() or self.client_address[0])[:60]

    def do_GET(self):
        path = self.path.split('?')[0].rstrip('/') or '/'
        if path in ('/', '/health'):
            return self.reply(200, {'ok': True, 'service': 'fgtm-runner'})
        if path == '/server-web-check':
            if not ADMIN_PASS:
                return self.send_html(200, page('Server web check', '<div class="wrap"><div class="card login"><h2>Not set up</h2><p class="muted">Add a variable named ADMIN_PASS in Render (Environment) and redeploy. Then open this page again.</p></div></div>'))
            sess = self.session()
            return self.send_html(200, dashboard_page(sess) if sess else login_page())
        self.reply(404, {'error': 'not found'})

    def panel_post(self, path):
        if not ADMIN_PASS:
            return self.send_html(403, login_page('Panel is not set up.'))
        try:
            n = int(self.headers.get('content-length', '0'))
            form = {k: v[0] for k, v in parse_qs(self.rfile.read(min(n, 4096)).decode('utf-8', 'replace')).items()}
        except Exception:
            return self.send_html(400, login_page('Bad request.'))
        if path == '/server-web-check/login':
            ip = self.client_ip()
            now = time.time()
            with LOCK:
                FAILS[ip] = [t for t in FAILS.get(ip, []) if t > now - 600]
                locked = len(FAILS[ip]) >= 5
            if locked:
                return self.send_html(429, login_page('Too many wrong attempts. Try again in 10 minutes.'))
            if hmac.compare_digest(form.get('password', '').encode(), ADMIN_PASS.encode()):
                with LOCK:
                    FAILS.pop(ip, None)
                return self.send_html(303, '', cookie='fgtm_panel=%s; %s; Max-Age=28800' % (make_session(), self.cookie_attrs()), redirect='/server-web-check')
            with LOCK:
                FAILS.setdefault(ip, []).append(now)
            time.sleep(1)
            return self.send_html(401, login_page('Wrong password.'))
        sess = self.session()
        if not sess:
            return self.send_html(303, '', redirect='/server-web-check')
        if path == '/server-web-check/logout':
            return self.send_html(303, '', cookie='fgtm_panel=; %s; Max-Age=0' % self.cookie_attrs(), redirect='/server-web-check')
        if path == '/server-web-check/action':
            if not hmac.compare_digest(form.get('csrf', ''), csrf_for(sess)):
                return self.send_html(403, login_page('Invalid request. Reload the page.'))
            name = site_name(form.get('site', ''))
            if name != 'unknown' or form.get('site', '').strip().lower() == 'unknown':
                with LOCK:
                    if form.get('do') == 'block' and name not in STATE['blocked'] and len(STATE['blocked']) < 500:
                        STATE['blocked'].append(name)
                    elif form.get('do') == 'unblock' and name in STATE['blocked']:
                        STATE['blocked'].remove(name)
                    save_state(True)
            return self.send_html(303, '', redirect='/server-web-check')
        self.send_html(404, login_page('Not found.'))

    def do_HEAD(self):
        code = 200 if self.path in ('/', '/health') else 404
        self.send_response(code)
        self.send_header('content-type', 'application/json')
        self.send_header('content-length', '0')
        self.end_headers()

    def do_POST(self):
        if self.path.startswith('/server-web-check'):
            return self.panel_post(self.path.split('?')[0].rstrip('/'))
        if self.path != '/run':
            return self.reply(404, {'error': 'not found'})
        if not KEY or not hmac.compare_digest(self.headers.get('x-runner-key', ''), KEY):
            return self.reply(403, {'error': 'forbidden'})
        try:
            n = int(self.headers.get('content-length', '0'))
            if n <= 0 or n > MAX_BODY:
                return self.reply(413, {'error': 'bad size'})
            job = json.loads(self.rfile.read(n))
            if job.get('entry') not in ENTRY or not isinstance(job.get('token'), str):
                return self.reply(400, {'error': 'bad job'})
        except Exception:
            return self.reply(400, {'error': 'bad request'})
        site = site_name(self.headers.get('x-site', ''))
        if is_blocked(site):
            note_blocked(site)
            return self.reply(403, {'error': 'this website is blocked on the server'})
        try:
            slot = slots.get(timeout=15)
        except queue.Empty:
            return self.reply(503, {'error': 'busy'})
        try:
            res = run_job(job, slot)
            note_site(site, str(job.get('bot_id', ''))[:40], self.client_ip(), bool(res.get('exit')) or res.get('timed_out'))
            self.reply(200, res)
        except Exception as e:
            self.reply(500, {'error': 'runner failure: ' + type(e).__name__})
        finally:
            slots.put(slot)


if __name__ == '__main__':
    load_state()
    os.makedirs(WORK, exist_ok=True)
    os.chmod(WORK, 0o711 if IS_ROOT else 0o700)
    if not KEY:
        print('WARNING: RUNNER_KEY is not set; all requests will be refused')
    ThreadingHTTPServer(('0.0.0.0', PORT), H).serve_forever()
