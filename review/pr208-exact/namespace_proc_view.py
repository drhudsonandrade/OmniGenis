"""Validate the visible procfs mount, not a lower mount hidden by unshare."""
import os

def need(ok,msg):
    if not ok: raise ValueError(msg)

def select_mount(data,active_id):
    need(len(data)<=2**20,'mountinfo cap')
    rows=[]
    for line in data.splitlines():
        left,right=line.split(b' - ',1)
        fields=left.split()
        fs=right.split()
        mid,_,_,root,location,vfs=fields[:6]
        need(not (location.startswith(b'/proc/') and location.split(b'/')[2].isdigit()),
             'overmounted proc PID')
        if mid==active_id:
            rows.append((root,location,vfs,fs))
    need(len(rows)==1,'ambiguous visible procfs mount ID')
    root,mount,vfs,fields=rows[0]
    need(root==b'/' and mount==b'/proc' and fields[0]==b'proc',
         'visible mount is not full procfs at /proc')
    options=(vfs+b','+fields[2]).split(b',')
    need(not any((o.startswith(b'hidepid=') and o!=b'hidepid=0') or o==b'subset=pid' for o in options),
         'restricted procfs visibility')

def verify_visible_proc():
    need(os.readlink('/proc/self')==str(os.getpid()),'PID namespace/procfs mismatch')
    fd=os.open('/proc',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC)
    try:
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
        again=os.open('/proc',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC)
        try:
            with open(f'/proc/self/fdinfo/{again}','rb') as f:
                row=[line.split()[1] for line in f.read(4097).splitlines() if line.startswith(b'mnt_id:')]
            need(mount_id()==active and row==[active] and os.path.samestat(os.fstat(fd),os.fstat(again)),
                 'visible procfs changed during verification')
        finally: os.close(again)
    finally: os.close(fd)
