"""FG TM BOT HOST - script runner (Python and PHP bots).

Stateless: every request carries the bot files, runs the entry script once for a
single Telegram update, and returns logs plus any changed data files.
Each run uses its own temporary folder and its own unprivileged user id.
"""
import hashlib, hmac, json, os, queue, resource, shutil, subprocess, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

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

    def do_GET(self):
        if self.path in ('/', '/health'):
            return self.reply(200, {'ok': True, 'service': 'fgtm-runner'})
        self.reply(404, {'error': 'not found'})

    def do_HEAD(self):
        code = 200 if self.path in ('/', '/health') else 404
        self.send_response(code)
        self.send_header('content-type', 'application/json')
        self.send_header('content-length', '0')
        self.end_headers()

    def do_POST(self):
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
        try:
            slot = slots.get(timeout=15)
        except queue.Empty:
            return self.reply(503, {'error': 'busy'})
        try:
            self.reply(200, run_job(job, slot))
        except Exception as e:
            self.reply(500, {'error': 'runner failure: ' + type(e).__name__})
        finally:
            slots.put(slot)


if __name__ == '__main__':
    os.makedirs(WORK, exist_ok=True)
    os.chmod(WORK, 0o711 if IS_ROOT else 0o700)
    if not KEY:
        print('WARNING: RUNNER_KEY is not set; all requests will be refused')
    ThreadingHTTPServer(('0.0.0.0', PORT), H).serve_forever()
