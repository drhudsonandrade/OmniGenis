"""Qualification-only boundary; no operational executor or live transport."""
import os,re
from pathlib import Path
HOST_PID_INO=4026531836
UNIT=re.compile(r'0::/system\.slice/omnigenis-ns-offline-[0-9]+-[0-9]+\.service')
_EXPECTED=None

def require(ok,msg):
    if not ok: raise RuntimeError(msg)

def namespace():
    st=os.stat('/proc/self/ns/pid')
    return (st.st_dev,st.st_ino)

def local_group():
    rows=Path('/proc/self/cgroup').read_text().splitlines()
    require(len(rows)==1 and UNIT.fullmatch(rows[0]) is not None,'wrong offline system unit')
    path=Path('/sys/fs/cgroup'+rows[0][3:])
    require(os.statvfs(path).f_flag & os.ST_RDONLY,'cgroup mount not read-only')
    require(all((path/k).exists() and not os.access(path/k,os.W_OK)
            for k in ('cgroup.procs','cgroup.threads','cgroup.subtree_control')),
            'worker can change cgroup membership')
    return rows[0]

def boundary(expected,group):
    ids=namespace()
    require(ids==expected and ids[1]!=HOST_PID_INO,'unapproved PID namespace')
    require(os.readlink('/proc/self')==str(os.getpid()) and
            os.stat('/proc/1/ns/pid').st_ino==ids[1],'wrong local procfs view')
    require(local_group()==group,'group differs from independent observer')
    fields=dict(line.split(':',1) for line in Path('/proc/self/status').read_text().splitlines() if ':' in line)
    require(os.getuid()==os.geteuid()==1000 and fields['NoNewPrivs'].strip()=='1' and
            all(int(fields[k],16)==0 for k in ('CapEff','CapPrm','CapBnd','CapAmb','CapInh')),
            'worker is privileged')
    interfaces=[x.split(':',1)[0].strip() for x in Path('/proc/net/dev').read_text().splitlines()[2:]]
    require(interfaces==['lo'],'qualification must be offline')
    return ids

def anchor(host_ns,host_pid):
    require(os.getpid()==1 and os.readlink('/proc/self/ns/pid')!=host_ns
            and host_pid.isdecimal() and int(host_pid)>1 and not Path('/proc',host_pid).exists(),
            'host PID namespace not isolated')
    ids=namespace();group=local_group()
    boundary(ids,group)
    require([int(p.name) for p in Path('/proc').iterdir() if p.name.isdecimal()]==[1],
            'offline namespace was not empty')
    return ids,group

def arm(dev,ino,group):
    global _EXPECTED
    require(_EXPECTED is None and os.getppid()==1 and os.getpid()!=1,'not a fresh publisher')
    ids=(int(dev),int(ino))
    boundary(ids,group)
    _EXPECTED=(ids,group)

def check(actual):
    require(_EXPECTED is not None,'no independent namespace binding')
    ids,group=_EXPECTED
    require(actual==ids and boundary(ids,group)==ids,'publisher namespace drift')
    return True
