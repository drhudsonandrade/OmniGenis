"""Offline peer gate for a root-provisioned local fixture socket."""
import os, re, select, socket, struct, time
from contextlib import ExitStack
from stage2_relay_contract import require

PREFIX='/system.slice/'
UNIT=re.compile(r'omnigenis-ns-offline-[0-9]+-[0-9]+\.service',re.ASCII)
CREDS=struct.Struct('3i')

def verify_unit(unit):
    require(type(unit) is str and UNIT.fullmatch(unit) is not None,'unbound manager unit')
    return '0::'+PREFIX+unit+'\n'

def _own(stack, label, release, *args):
    def close(_type, primary, _traceback):
        try: release(*args)
        except BaseException as cleanup:
            if primary is None: raise
            primary.add_note(label+' failed: '+type(cleanup).__name__)
    stack.push(close)

def check_peer(stream,unit,*,uid=1000,gid=1000):
    group=verify_unit(unit)
    pid,who,group_id=CREDS.unpack(stream.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,CREDS.size))
    require(pid>1 and (who,group_id)==(uid,gid),'unexpected relay peer identity')
    option=getattr(socket,'SO_PEERPIDFD',None)
    if option is None:
        # Python 3.12 omits the option on the qualified Linux x86-64 host.
        host=os.uname()
        require((host.sysname,host.machine)==('Linux','x86_64'),'socket peer pidfd unavailable')
        option=77  # Linux x86-64 UAPI SO_PEERPIDFD
    pin=stream.getsockopt(socket.SOL_SOCKET,option)
    with ExitStack() as owner:
        _own(owner, 'peer validation pin close', os.close, pin)
        require(not select.select([pin],[],[],0)[0],'relay peer exited')
        with ExitStack() as proc_fds:
            proc=os.open('/proc/'+str(pid),os.O_RDONLY|os.O_DIRECTORY|os.O_CLOEXEC|os.O_NOFOLLOW)
            _own(proc_fds, 'peer proc directory close', os.close, proc)
            fd=os.open('cgroup',os.O_RDONLY|os.O_CLOEXEC|os.O_NOFOLLOW,dir_fd=proc)
            _own(proc_fds, 'peer cgroup file close', os.close, fd)
            rows=os.read(fd,4096).decode('ascii')
        require(not select.select([pin],[],[],0)[0] and rows==group,'relay peer outside exact unit')
        owner.pop_all()
        return pin

def guard_alive(pin, cut):
    require(time.monotonic()<cut,'relay session elapsed')
    require(not select.select([pin],[],[],0)[0],'relay peer exited in session')

def accept_one(listener,unit,cut,*,alive=None):
    verify_unit(unit)
    while True:
        remaining=cut-time.monotonic()
        require(remaining>0,'relay accept deadline')
        if alive is not None:
            alive()
            remaining=cut-time.monotonic()
            require(remaining>0,'relay accept deadline')
        listener.settimeout(remaining if alive is None else min(remaining,.05))
        try:
            s,_=listener.accept()
            break
        except socket.timeout:
            if alive is None: raise
    with ExitStack() as owner:
        _own(owner, 'accepted stream close', s.close)
        require(time.monotonic()<cut,'relay accept deadline')
        pin=check_peer(s,unit)
        _own(owner, 'accepted peer pin close', os.close, pin)
        require(time.monotonic()<cut,'relay accept deadline after peer validation')
        owner.pop_all()
    return s,pin
