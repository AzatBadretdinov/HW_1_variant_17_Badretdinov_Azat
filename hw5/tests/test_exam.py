"""Linux UDP tests, including injected packet loss, duplication and reordering."""
from collections import deque
import errno
import os
from pathlib import Path
import re
import signal
import socket
import struct
import secrets
import select
import threading
import heapq
import subprocess as sp
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "results"
RESULTS.mkdir(exist_ok=True)
PASSED = []


def read_log(path):
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        if e.errno not in (errno.ENOENT, errno.ENODATA):
            raise
        return ""


class Session:
    def __init__(self, name, *args):
        self.name = name
        self.log = RESULTS / (name + ".log")
        self.log.unlink(missing_ok=True)
        self.stdout = tempfile.TemporaryFile()
        self.stderr = tempfile.TemporaryFile()
        self.children = []
        self.streams = []
        self.sockets = []
        self.relays = []
        self.server = sp.Popen([str(ROOT / "exam-server"), "--host", "127.0.0.1", "--port", "0",
            "--max-time", "1000", "--log", str(self.log), *map(str, args)],
            stdout=self.stdout, stderr=self.stderr)
        line = self.wait("LISTEN")
        self.host = "127.0.0.1"
        self.port = int(re.search(r"port=(\d+)", line)[1])

    def wait(self, marker, count=1):
        end = time.monotonic() + 6
        while time.monotonic() < end:
            data = read_log(self.log)
            if data.count(marker) >= count:
                return data
            assert self.server.poll() is None, (self.name, data)
            time.sleep(.005)
        raise AssertionError((self.name, marker, read_log(self.log)))

    def client(self, role, id=None):
        stream = tempfile.TemporaryFile()
        self.streams.append(stream)
        cmd = [str(ROOT / ("exam-" + role)), "--host", self.host, "--port", str(self.port)]
        if id is not None:
            cmd += ["--id", str(id)]
        p = sp.Popen(cmd, stdout=stream, stderr=self.stderr)
        self.children.append((p, stream, role))
        return p, stream

    def actors(self, students=6, teachers=2):
        for i in range(1, teachers + 1):
            self.client("teacher", i)
        for i in range(1, students + 1):
            self.client("student", i)

    def raw(self):
        peer = UDPPeer(self.host, self.port)
        self.sockets.append(peer)
        return peer

    def lossy(self):
        relay = Relay(self.host, self.port)
        self.relays.append(relay)
        self.port = relay.port
        return relay

    def finish(self, reason="complete", code=0, ignored=()):
        rc = self.server.wait(timeout=20)
        self.stderr.seek(0)
        assert rc == code, (self.name, rc, self.stderr.read().decode(), read_log(self.log))
        self.stdout.seek(0)
        text = self.stdout.read().decode()
        assert text == read_log(self.log)
        assert f"ИТОГ reason={reason} " in text, text
        for p, stream, role in self.children:
            status = p.wait(timeout=3)
            stream.seek(0)
            out = stream.read().decode()
            if p not in ignored:
                assert status == 0, (self.name, role, status, out)
                if role == "monitor":
                    assert "SNAPSHOT " in out and "END_SNAPSHOT " in out and "ИТОГ reason=" in out
                    events = list(map(int, re.findall(r"^EVENT (\d+)", out, re.M)))
                    if events:
                        assert events == list(range(events[0], events[-1] + 1)), out
        validate(text)
        PASSED.append(self.name)
        print("PASS", self.name)
        return text

    def close(self):
        for relay in self.relays:
            relay.close()
        for sock in self.sockets:
            sock.close()
        for p, _, _ in self.children:
            if p.poll() is None:
                p.terminate()
        if self.server.poll() is None:
            self.server.terminate()
        for p in [self.server, *(c[0] for c in self.children)]:
            try:
                p.wait(timeout=2)
            except sp.TimeoutExpired:
                p.kill()
                p.wait()
        for stream in [self.stdout, self.stderr, *self.streams]:
            stream.close()


def validate(text):
    fifo, busy, tickets, received = deque(), {}, {}, {}
    seq = list(map(int, re.findall(r"^EVENT (\d+)", text, re.M)))
    assert seq == list(range(1, len(seq) + 1))
    for line in text.splitlines():
        m = re.search(r"БИЛЕТ student=(\d+) ticket=(\d+)", line)
        if m:
            id, ticket = map(int, m.groups())
            assert id not in tickets and ticket not in tickets.values()
            tickets[id] = ticket
        m = re.search(r"ОЧЕРЕДЬ student=(\d+) size=(\d+) capacity=(\d+)", line)
        if m:
            id, size, capacity = map(int, m.groups())
            assert id not in fifo
            fifo.append(id)
            assert len(fifo) == size <= capacity
        m = re.search(r"ПРОВЕРКА teacher=(\d+) student=(\d+) job=(\d+)", line)
        if m:
            teacher, id, job = map(int, m.groups())
            assert teacher not in busy and fifo.popleft() == id
            busy[teacher] = (id, job)
        m = re.search(r"ВОЗВРАТ student=(\d+)", line)
        if m:
            id = int(m[1])
            matches = [t for t, v in busy.items() if v[0] == id]
            assert len(matches) == 1
            del busy[matches[0]]
        m = re.search(r"ПРОВЕРЕНО teacher=(\d+) student=(\d+) grade=(\d+) job=(\d+)", line)
        if m:
            teacher, id, grade, job = map(int, m.groups())
            assert busy.pop(teacher) == (id, job) and 2 <= grade <= 5
        m = re.search(r"ОЦЕНКА student=(\d+) grade=(\d+)", line)
        if m:
            id, grade = map(int, m.groups())
            assert id not in received and 2 <= grade <= 5
            received[id] = grade
    end = re.search(r"ИТОГ reason=(\w+) admitted=(\d+) completed=(\d+) unfinished=(\d+) rejected=(\d+)", text)
    assert end
    reason, admitted, completed, unfinished, rejected = end.groups()
    admitted, completed, unfinished, rejected = map(int, (admitted, completed, unfinished, rejected))
    assert admitted == completed + unfinished and completed == len(received)
    rows = re.findall(r"СТУДЕНТ id=(\d+) ticket=(\d+) state=(\w+) teacher=(\d+) grade=(\d+)", text)
    assert len(rows) == admitted + rejected
    assert sum(r[2] == "done" for r in rows) == completed
    for id, ticket, state, teacher, grade in rows:
        if state == "done":
            assert received[int(id)] == int(grade)
    if reason == "complete":
        assert unfinished == 0 and not busy and not fifo


def scenario(name, args, action, **finish):
    session = Session(name, *args)
    try:
        action(session)
        return session.finish(**finish)
    finally:
        session.close()



class UDPPeer:
    def __init__(self, host, port):
        self.sock=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
        self.sock.connect((host,port));self.sock.settimeout(.05)
        self.session=secrets.randbits(64) or 1
        self.seq=0;self.received=0;self.messages=[]
    def packet(self, kind, seq, body=b""):
        self.sock.send(struct.pack("!4sQII",b"EXU5",self.session,kind,seq)+body)
    def pump(self):
        try: data=self.sock.recv(2048)
        except socket.timeout: return None
        if len(data)<20:return None
        magic,session,kind,seq=struct.unpack("!4sQII",data[:20])
        assert magic==b"EXU5" and session==self.session
        if kind==3:self.packet(4,0)
        elif kind==1:
            if seq==self.received+1:
                self.received=seq;self.messages.append(data[20:].decode().strip())
            if seq<=self.received:self.packet(2,seq)
        return (kind,seq)
    def send(self, text):
        self.seq+=1
        end=time.monotonic()+5
        sent=0
        while time.monotonic()<end:
            if time.monotonic()-sent>.08:
                self.packet(1,self.seq,text.encode()+b"\n");sent=time.monotonic()
            if self.pump()==(2,self.seq):return
        raise AssertionError("Missing UDP acknowledgement")
    def get(self,prefix):
        end=time.monotonic()+5
        while time.monotonic()<end:
            for i,line in enumerate(self.messages):
                if line.startswith(prefix):return self.messages.pop(i)
            self.pump()
        raise AssertionError((prefix,self.messages))
    def close(self):self.sock.close()


class Relay:
    """A UDP-only proxy; deterministic faults apply in both directions."""
    def __init__(self,host,port):
        self.server=(host,port)
        self.sock=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1",0));self.port=self.sock.getsockname()[1]
        self.clients={};self.running=True;self.pending=[];self.counter=0
        self.dropped=self.duplicated=self.reordered=0
        self.thread=threading.Thread(target=self.loop,daemon=True);self.thread.start()
    def loop(self):
        while self.running:
            ready,_,_=select.select([self.sock],[],[],.005)
            if ready:
                data,source=self.sock.recvfrom(2048)
                if len(data)<20:continue
                token=data[4:12]
                if source==self.server:
                    target=self.clients.get(token)
                    if target is None:continue
                else:
                    self.clients[token]=source;target=self.server
                self.counter+=1
                if self.counter%7==0:self.dropped+=1;continue
                delay=.06 if self.counter%11==0 else 0
                if delay:self.reordered+=1
                heapq.heappush(self.pending,(time.monotonic()+delay,self.counter,data,target))
                if self.counter%5==0:
                    self.duplicated+=1
                    heapq.heappush(self.pending,(time.monotonic()+.025,self.counter,data,target))
            while self.pending and self.pending[0][0]<=time.monotonic():
                _,_,data,target=heapq.heappop(self.pending)
                self.sock.sendto(data,target)
    def close(self):
        self.running=False;self.thread.join(timeout=2);self.sock.close()

scenario("normal", [], lambda s: (s.client("monitor"), s.actors()))
text=scenario("queue_fixed", ["--queue",1,"--prep-min",1,"--prep-max",1,
    "--check-time",10,"--ticket-mode","sequential","--grade-mode","ticket"],
    lambda s:(s.client("monitor"),s.actors(6,1)))
assert "ОЖИДАНИЕ" in text
for id in range(1,7):assert f"ОЦЕНКА student={id} grade={2+(id-1)%4}" in text
text=scenario("shortage",["--tickets",2],lambda s:s.actors())
assert "admitted=2 completed=2 unfinished=0 rejected=4" in text
scenario("empty",["--students",0],lambda s:None)
scenario("no_tickets",["--tickets",0],lambda s:s.actors())
scenario("timeout",["--max-time",30,"--prep-min",100,"--prep-max",100],
    lambda s:(s.client("monitor"),s.actors()),reason="timeout")
scenario("missing_participant",["--max-time",30],lambda s:s.actors(5,2),reason="timeout")
scenario("capacity",["--students",32,"--teachers",32,"--tickets",32,"--max-time",3000],
    lambda s:(s.client("monitor"),s.actors(32,32)))

s=Session("monitor_reconnect")
try:
    old=s.client("monitor")[0]
    s.client("monitor");s.client("monitor");s.wait("role=WATCH",3)
    old.terminate();assert old.wait(timeout=3)==143
    s.wait("ОТКЛЮЧЕНИЕ role=watch")
    s.client("monitor");s.actors();s.finish(ignored=(old,))
finally:s.close()

for sig in (signal.SIGINT,signal.SIGTERM):
    def stop(s,sig=sig):
        s.client("monitor");s.actors();s.wait("ПРОВЕРКА ");s.server.send_signal(sig)
    scenario(f"server_signal_{int(sig)}",["--check-time",1000],stop,
        reason="interrupted",code=128+int(sig))

s=Session("teacher_reconnect","--students",1,"--teachers",1,"--check-time",30)
try:
    old,_=s.client("teacher",1);s.client("student",1);s.wait("ПРОВЕРКА ")
    old.kill();old.wait(timeout=3);s.wait("ВОЗВРАТ ")
    s.client("teacher",1);s.finish(ignored=(old,))
finally:s.close()

s=Session("student_reconnect","--students",1,"--teachers",1,"--prep-min",1000,"--prep-max",1000,
          "--delay-ms",1,"--max-time",15000)
try:
    s.client("teacher",1);old,_=s.client("student",1);s.wait("БИЛЕТ ")
    old.terminate();old.wait(timeout=3);s.wait("ОТКЛЮЧЕНИЕ role=student")
    s.client("student",1);s.finish(ignored=(old,))
finally:s.close()

s=Session("offline_result","--students",1,"--teachers",1,"--check-time",60)
try:
    s.client("teacher",1);peer=s.raw();peer.send("HELLO STUDENT 1")
    ticket=int(peer.get("PREPARE").split()[1]);peer.send(f"READY {ticket}")
    s.wait("ПРОВЕРЕНО ");peer.close();s.wait("ОТКЛЮЧЕНИЕ role=student")
    s.client("student",1);s.finish()
finally:s.close()

s=Session("protocol_validation","--students",1,"--teachers",1)
try:
    p=s.raw();p.send("HELLO TEACHER 1");p.get("WELCOME")
    duplicate=s.raw();duplicate.send("HELLO TEACHER 1");duplicate.get("ERROR")
    p.send("NOT_A_COMMAND");p.get("ERROR")
    s.wait("ОТКЛЮЧЕНИЕ role=teacher")
    # Old, duplicated transport frames must not be dispatched again.
    p.packet(1,1,b"HELLO TEACHER 1\n")
    invalid=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
    for data in [b"invalid",b"EXU5"+b"x"*900,struct.pack("!4sQII",b"EXU5",123,1,1)+b"HELLO\x00WATCH 0\n"]:
        invalid.sendto(data,(s.host,s.port))
    invalid.close()
    s.actors(1,1);s.finish()
finally:s.close()

# Confirm server shutdown and result identity despite faults in both directions.
for label,action in [("lossy_network",None),("lossy_shutdown",signal.SIGTERM)]:
    s=Session(label,"--students",3,"--teachers",2,"--tickets",3,"--max-time",3000,
              "--check-time",1000 if action else 4)
    try:
        relay=s.lossy();s.client("monitor");s.actors(3,2)
        if action:s.wait("ПРОВЕРКА ");s.server.send_signal(action)
        s.finish(reason="interrupted" if action else "complete",code=143 if action else 0)
        assert relay.dropped and relay.duplicated and relay.reordered
        (RESULTS/(label+"-faults.txt")).write_text(
            f"dropped={relay.dropped} duplicated={relay.duplicated} reordered={relay.reordered}\n")
    finally:s.close()

for seed in range(1,4):
    scenario(f"stress_{seed}",["--seed",seed,"--students",20,"--tickets",20,"--teachers",4,
             "--queue",1,"--max-time",3000],lambda s:(s.client("monitor"),s.actors(20,4)))

ip=sp.check_output(["hostname","-I"],text=True).split()[0]
assert not ip.startswith("127.")
s=Session("network_interface","--host","0.0.0.0")
try:s.host=ip;s.client("monitor");s.actors();s.finish()
finally:s.close()

for args in [[],["--host","bad","--port",0],["--host","127.0.0.1","--port",-1],
             ["--host","127.0.0.1","--port",0,"--teachers",0]]:
    p=sp.run([str(ROOT/"exam-server"),*map(str,args)],capture_output=True,timeout=3)
    assert p.returncode==2
PASSED.append("invalid_options_4_cases")
for role in ("student","teacher","monitor"):
    p=sp.run([str(ROOT/("exam-"+role)),"--host","127.0.0.1","--port","1",
              *([] if role=="monitor" else ["--id","1"])],capture_output=True,timeout=5)
    assert p.returncode==2
PASSED.append("unavailable_server_3_roles")
summary=f"{len(PASSED)} scenarios passed on Linux UDP.\n"+"\n".join(PASSED)+"\n"
(RESULTS/"test-summary.txt").write_text(summary,encoding="utf-8")
print(summary.splitlines()[0])
