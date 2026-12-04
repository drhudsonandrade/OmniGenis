"""Qualification-only post-grant relay transport. No network or GitHub credentials."""
import os
import re
import socket
import stat
import struct
import time
from stage2_relay_channel import Client,close_guard
from stage2_relay_contract import require

def connect_unix(path, *, expected_uid, listener_uid, cutoff, check):
    require(type(path) is str and re.fullmatch(r'/run/ogn-stage2-relay-[0-9]+-[0-9]+/bridge\.sock',path,re.ASCII) is not None,
            'unbound qualification socket path')
    parent=os.stat(os.path.dirname(path),follow_symlinks=False)
    peer=os.stat(path,follow_symlinks=False)
    require(stat.S_ISDIR(parent.st_mode) and parent.st_uid==0 and not parent.st_mode&0o022,
            'socket parent is not manager-owned')
    require(stat.S_ISSOCK(peer.st_mode) and peer.st_uid==expected_uid and stat.S_IMODE(peer.st_mode)==0o600,
            'unexpected socket owner or mode')
    check()
    remaining=cutoff-time.monotonic()
    if remaining<=0: raise TimeoutError('relay connect budget')
    s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
    with close_guard(s.close, 'relay connection close', on_success=False):
        s.settimeout(min(.1,remaining))
        s.connect(path)
        _,uid,_=struct.unpack('3i',s.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,struct.calcsize('3i')))
        after=os.stat(path,follow_symlinks=False)
        require(uid==listener_uid and os.path.samestat(peer,after),'socket identity changed')
        check()
        if time.monotonic()>=cutoff: raise TimeoutError('relay connect budget')
        return s

class PostGrantRelay:
    def __init__(self, connector, *, gh, admit, check, deadline,shared_deadline=False):
        self.connector=connector; self.gh=str(gh); self.admit=admit
        self.check=check; self.deadline=deadline; self.client=None; self.ended=False
        self.shared_deadline=shared_deadline
    def __call__(self,argv,*,cwd,timeout,env):
        started=time.monotonic()
        with close_guard(self.close, 'post-grant relay close', on_success=False):
            require(not self.ended and cwd is None and type(argv) is list and argv[:2]==[self.gh,'api'],
                    'invalid relay invocation')
            require(type(timeout) in (float,int) and 0<timeout<=60,'invalid read time')
            self.check()
            cutoff=min(started+timeout,self.deadline)
            if time.monotonic()>=cutoff: raise TimeoutError('read budget')
            self.admit('helper')
            self.check()
            if time.monotonic()>=cutoff: raise TimeoutError('read budget after grant')
            if self.client is None:
                stream=self.connector(cutoff=cutoff,check=self.check)
                with close_guard(stream.close, 'unclaimed relay stream close', on_success=False):
                    self.client=Client(stream)
            # The exact same operation obtained its helper grant above,
            # including before the first connection could be opened.
            self.check()
            remaining=cutoff-time.monotonic()
            if remaining<=0: raise TimeoutError('read budget before relay request')
            return self.client.query(argv[2:],min(timeout,remaining),check=self.check,admit=_already_granted,deadline=cutoff,
                                     shared_deadline=self.shared_deadline)
    def close(self):
        self.ended=True
        client,self.client=self.client,None
        if client is not None: client.close()

def _already_granted(label):
    require(label=='helper','wrong relay grant class')
