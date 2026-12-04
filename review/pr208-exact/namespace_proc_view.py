"""Validate the visible procfs mount, not a lower mount hidden by unshare."""
from contextlib import contextmanager
import os
import time

def need(ok,msg):
    if not ok: raise ValueError(msg)

def select_mount(data,active_id):
    need(len(data)<=2**20,'mountinfo cap')
    parents={}
    children={}
    numeric=set()
    visible=None
    for line in data.splitlines():
        left,right=line.split(b' - ',1)
        fields=left.split()
        fs=right.split()
        mid,parent,_,root,location,vfs=fields[:6]
        need(mid.isdigit() and parent.isdigit() and mid not in parents,'invalid or duplicate mount ID')
        parents[mid]=(parent,location)
        children.setdefault(parent,[]).append(mid)
        if location.startswith(b'/proc/') and location.split(b'/')[2].isdigit():
            numeric.add(mid)
        if mid==active_id:
            visible=(root,location,vfs,fs)
    need(visible is not None,'missing visible procfs mount ID')
    root,mount,vfs,fields=visible
    need(root==b'/' and mount==b'/proc' and fields[0]==b'proc',
         'visible mount is not full procfs at /proc')
    options=(vfs+b','+fields[2]).split(b',')
    need(not any((o.startswith(b'hidepid=') and o!=b'hidepid=0') or o==b'subset=pid' for o in options),
         'restricted procfs visibility')
    # A mount stacked at /proc has the covered mount as its parent.
    # Only descendants proved to belong to a covered layer can be ignored.
    covered=set()
    parent=parents[active_id][0]
    while parent in parents and parents[parent][1]==b'/proc':
        need(parent!=active_id and parent not in covered,'cyclic proc mount stack')
        covered.add(parent)
        parent=parents[parent][0]
    pending=list(covered)
    while pending:
        for child in children.get(pending.pop(),()):
            if child!=active_id and child not in covered:
                covered.add(child)
                pending.append(child)
    need(numeric<=covered,'overmounted proc PID')

@contextmanager
def _proc_mount_fd():
    fd=os.open('/proc',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC)
    try:
        yield fd
    except BaseException as primary:
        if not hasattr(primary,'proc_mount_cleanup'):
            primary.proc_mount_cleanup=[]
        if not hasattr(primary,'refused_ns'):
            try:
                primary.refused_ns=time.monotonic_ns()
            except BaseException as clock_error:
                primary.refused_ns=None
                primary.proc_mount_cleanup.append('secondary: procfs refusal timestamp unavailable: '+repr(clock_error)[:512])
        try:
            os.close(fd)
        except BaseException as secondary:
            primary.proc_mount_cleanup.append('secondary: '+repr(secondary)[:512])
        raise
    else:
        os.close(fd)

def verify_visible_proc():
    need(os.readlink('/proc/self')==str(os.getpid()),'PID namespace/procfs mismatch')
    with _proc_mount_fd() as fd:
        def mount_id():
            with open(f'/proc/self/fdinfo/{fd}','rb') as f:
                raw=f.read(4097)
            need(len(raw)<=4096,'fdinfo cap')
            ids=[line.split()[1] for line in raw.splitlines() if line.startswith(b'mnt_id:')]
            need(len(ids)==1 and ids[0].isdigit(),'proc descriptor mount ID missing')
            return ids[0]
        active=mount_id()
        with open('/proc/self/mountinfo','rb') as f:
            data=f.read(2**20+1)
        select_mount(data,active)
        with _proc_mount_fd() as again:
            with open(f'/proc/self/fdinfo/{again}','rb') as f:
                row=[line.split()[1] for line in f.read(4097).splitlines() if line.startswith(b'mnt_id:')]
            need(mount_id()==active and row==[active] and os.path.samestat(os.fstat(fd),os.fstat(again)),
                 'visible procfs changed during verification')
