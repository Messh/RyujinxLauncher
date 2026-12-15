"""
Runs the real Vector with vector.yaml.tmpl against a local stand-in for VictoriaLogs.
Needs `vector` in PATH (macOS/Linux):  python3 vector/test_vector.py
"""
import base64, collections, gzip, http.server, json, os, re, subprocess, sys, tempfile, threading, time
from unittest.mock import MagicMock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))
sys.modules["tkinter"] = MagicMock()   # only for the error dialogs
from Core import Log

TMP = tempfile.mkdtemp()
LOGS = os.path.join(TMP, "Eden [x]", "log")
DATA = os.path.join(TMP, "data")
os.makedirs(LOGS)
os.makedirs(DATA)
got, auth, paths = [], set(), set()


class Server(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        got.extend(json.loads(line) for line in body.splitlines())
        auth.add(self.headers.get("Authorization"))
        paths.add(self.path)
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Server)
threading.Thread(target=server.serve_forever, daemon=True).start()

glob_dir = re.sub(r"[\[\]]", r"[\g<0>]", LOGS)
conf = open(os.path.join(HERE, "vector.yaml.tmpl"), encoding="utf-8").read()
for key, value in {
    "@DATA_DIR@": DATA,
    "@SECRET_COMMAND@": """'/bin/sh', '-c', 'echo "{\\"VL_PASSWORD\\":{\\"value\\":\\"pw\\",\\"error\\":null}}"'""",
    "@LAUNCHER_LOGS@": f"'{TMP}/missing/logs/*Launcher.jsonl', '{glob_dir}/*Launcher.jsonl'",
    "@EMULATOR_LOGS@": f"'{glob_dir}/*_log.txt', '{glob_dir}/Ryujinx_*.log'",
    "@VL_URL@": f"http://127.0.0.1:{server.server_port}",
    "@VL_USER@": "me",
}.items():
    assert key in conf, key
    conf = conf.replace(key, value)
path = os.path.join(TMP, "vector.yaml")
open(path, "w", encoding="utf-8").write(conf)


def launcher_run(lines):
    """One start of the launcher, with its real logger; each one overwrites the files."""
    Log.init_log(LOGS, "1.0", "EdenLauncher")
    Log._has_console = False
    Log.event("start", "start", version="1.0")
    for i in range(lines):
        Log.log("INFO", "x" * (i % 7) + " line", i)
    Log.log("WARNING", "careful ñ")
    try:
        1 / 0
    except ZeroDivisionError as e:
        Log.log("EXCEPTION", "boom", e)
    Log.event("end", "failed", "error", result="failed", exit_code=1)
    with open(os.path.join(LOGS, "EdenLauncher.jsonl"), encoding="utf-8") as f:
        return [json.loads(line) for line in f]


vector = subprocess.Popen(["vector", "-q", "--config", path])
try:
    time.sleep(3)
    sent = []
    for lines in (20, 5, 60):
        sent += launcher_run(lines)
        time.sleep(4)
    with open(os.path.join(LOGS, "eden_log.txt"), "w", encoding="utf-8") as f:
        f.write("[ 0.1] Common <Info> a\n\n[ 0.2] HID <Error> b\n[ 0.3] HID <Warning> c\n[ 0.3] HID <Warning> c\n")
    for name in ("Ryujinx_1.log", "Ryujinx_2.log"):   # same first line
        with open(os.path.join(LOGS, name), "w", encoding="utf-8") as f:
            f.write(f"00:00:00.001 |N| Ryujinx\n00:00:00.002 |E| {name}\n")
    time.sleep(4)
finally:
    vector.terminate()
    vector.wait()

launcher = sorted((e for e in got if e["origin"] == "launcher"), key=lambda e: e["timestamp"])
keys = ("msg", "kind", "level", "run_id", "emulator", "job", "event", "result", "exit_code", "version")
want = [[e.get(k) for k in keys] for e in sent]
have = [[e.get("message" if k == "msg" else k) for k in keys] for e in launcher]
assert have == want, (len(have), len(want))          # all of them, once, in order
assert len({e["run_id"] for e in launcher}) == 3
assert collections.Counter(e["kind"] for e in launcher)["event"] == 6
assert any("ZeroDivisionError" in e["message"] and "\n" in e["message"] for e in launcher)
utc = time.strftime("%Y-%m-%dT%H", time.gmtime())
assert launcher[-1]["timestamp"].startswith(utc) or time.gmtime().tm_min == 0, "time zone"
emulator = [e for e in got if e["origin"] == "emulator" and e["emulator"] == "eden"]
ryujinx = sorted(e["message"][-13:] for e in got if e["emulator"] == "ryujinx" and e["level"] == "error")
assert ryujinx == ["Ryujinx_1.log", "Ryujinx_2.log"], ryujinx
assert [e["level"] for e in emulator] == ["info", "error", "warn", "warn"], emulator
assert {(e["emulator"], e["job"]) for e in got} == {("eden", "retro-launcher"), ("ryujinx", "retro-launcher")} and all(e["host"] for e in got)
assert auth == {"Basic " + base64.b64encode(b"me:pw").decode()}
assert paths == {"/insert/jsonline?_stream_fields=job,host,kind,emulator&_msg_field=message&_time_field=timestamp"}
print("ok", len(got), "lines")
