"""Private offline Stage 2 relay framing; no live sockets or credentials."""
import json
import select
import socket
import struct
import time
from contextlib import contextmanager, nullcontext
from stage2_relay_contract import MAX_REQUEST, MAX_RESPONSE, require

HEADER=struct.Struct("!II")
MAX_SEQ=256
SLICE=.02

@contextmanager
def close_guard(close, label, *, on_success=True):
    try:
        yield
    except BaseException as primary:
        try: close()
        except BaseException as cleanup:
            primary.add_note(label+' failed: '+type(cleanup).__name__)
        raise
    else:
        if on_success: close()

def exchange_socket():
    return socket.socketpair(socket.AF_UNIX,socket.SOCK_STREAM)

def _exchange(s, buf, *, receiving, deadline, check):
    while buf:
        check()
        left=deadline-time.monotonic()
        if left<=0: raise TimeoutError("relay deadline")
        rr,ww,_=select.select([s] if receiving else [], [] if receiving else [s],[],min(left,SLICE))
        if not (rr or ww): continue
        check()
        if time.monotonic()>=deadline: raise TimeoutError("relay deadline")
        try: n=s.recv_into(buf) if receiving else s.send(buf)
        except BlockingIOError: continue
        if not n: raise EOFError("relay closed mid-frame")
        buf=buf[n:]
    check()
    if time.monotonic()>=deadline: raise TimeoutError("relay deadline")

def _read(s,n,deadline,check):
    b=bytearray(n)
    _exchange(s,memoryview(b),receiving=True,deadline=deadline,check=check)
    return bytes(b)

def _write(s,b,deadline,check):
    _exchange(s,memoryview(b),receiving=False,deadline=deadline,check=check)

def _recv(s,seq,bound,deadline,check):
    got,n=HEADER.unpack(_read(s,HEADER.size,deadline,check))
    require(got==seq and 0<n<=bound,"invalid relay frame")
    return _read(s,n,deadline,check)

def _send(s,seq,b,bound,deadline,check):
    require(type(b) is bytes and 0<len(b)<=bound,"invalid local frame")
    _write(s,HEADER.pack(seq,len(b)),deadline,check)
    _write(s,b,deadline,check)

class Channel:
    def __init__(self,s):
        require(s.family==socket.AF_UNIX and s.getsockopt(socket.SOL_SOCKET,socket.SO_TYPE)==socket.SOCK_STREAM,
                "not an inherited Unix stream")
        s.setblocking(False)
        self.s=s
        self.seq=0
        self._closed=False
    def close(self):
        if not self._closed:
            self._closed=True
            self.s.close()
    def _next(self):
        self.seq+=1
        require(self.seq<=MAX_SEQ,"relay request count exceeded")
        return self.seq

class Client(Channel):
    def query(self,args,duration,*,check,admit,deadline,shared_deadline=False):
        with close_guard(self.close, 'relay client close', on_success=False):
            check()
            admit("helper")
            check()
            seq=self._next()
            request=dict(api_args=args,timeout_s=duration)
            if shared_deadline:
                request['deadline_monotonic_s']=deadline
            data=json.dumps(request,allow_nan=False,separators=(",",":")).encode()
            _send(self.s,seq,data,MAX_REQUEST,deadline,check)
            response=_recv(self.s,seq,MAX_RESPONSE,deadline,check).decode("utf-8")
            check()
            if time.monotonic()>=deadline: raise TimeoutError("relay deadline")
            return response

class Server(Channel):
    def handle_one(self,dispatch,*,check,deadline,response_deadline=None,caller_owns_stream=False):
        guard = nullcontext() if caller_owns_stream else close_guard(self.close, 'relay server close', on_success=False)
        with guard:
            seq=self._next()
            data=_recv(self.s,seq,MAX_REQUEST,deadline,check)
            check()
            out=dispatch(data)
            check()
            if response_deadline is not None: deadline=min(deadline,response_deadline())
            _send(self.s,seq,out.encode("utf-8"),MAX_RESPONSE,deadline,check)
