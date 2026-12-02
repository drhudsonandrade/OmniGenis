import ast,errno,select
from pathlib import Path
from types import SimpleNamespace as S
p=Path(__file__).resolve().with_name('supervisor_readonly_recheck_candidate.py')
tree=ast.parse(p.read_bytes())
g=[f for c in tree.body if isinstance(c,ast.ClassDef) and c.name=='Measurement' for f in c.body if isinstance(f,ast.FunctionDef) and f.name=='terminal_worker_recheck']
f,=g
def expect(condition,case):
    if not condition: raise AssertionError(case)
def scenario(case):
    times=[10000000]; calls=[]; reads=[0]
    def clock():return times[0]
    inode=S(st_dev=5,st_ino=6)
    info=(22,100,True)
    def obs(*args):
        reads[0]+=1
        if reads[0]==2 and case in ('success','timeout-after-readiness'):raise FileNotFoundError()
        return info,None
    def openfd(*args):
        calls.append('open')
        if case=='denied':raise PermissionError(errno.EPERM,'denied')
        return 81
    def poll(ms):
        expect(ms==0,'probe requested a blocking poll')
        calls.append('poll')
        if case=='still-running':return []
        if case=='invalid-mask':return [(81,select.POLLERR)]
        if case=='timeout-after-readiness':times[0]+=3_000_000
        if case=='expired-in-poll':times[0]+=4_000_000
        return [(81,select.POLLIN)]
    def absent(pid):
        calls.append('original pinned absence')
        if case=='timeout-after-readiness':times[0]+=2_000_000
        return dict(pid=pid,ppid=22,start_ticks=100,proc_dev=5,proc_ino=6,numeric_path_absent=True,pin_stat_error='FileNotFoundError')
    class Transition(RuntimeError):pass
    def changed(*args):raise Transition()
    env=dict(clock=clock,GONE=(FileNotFoundError,ProcessLookupError),_stat=obs,_pidfd_name=lambda *_:None,
      os=S(pidfd_open=openfd,close=lambda fd:calls.append('close'),stat=lambda *_a,**_k:S(st_dev=8,st_ino=6) if case=='reused' else inode,
           fstat=lambda _:inode,path=S(samestat=lambda a,b:a==b)),
      select=S(POLLIN=select.POLLIN,POLLHUP=select.POLLHUP,poll=lambda:S(register=lambda *_:None,poll=poll)))
    exec(compile(ast.Module(body=[f],type_ignores=[]),str(p),'exec'),env)
    ctx=S(cfg={'product_group_recheck':False,'readonly_collector_group_recheck':case!='disabled'},
          previous={} if case=='untrusted' else {41:(8,(22,100,False))},owner=10,work_active=True,
          terminal_group_debit=case=='spent',receipt={'samples':[{'sequence':29}]})
    m=S(a=ctx,child=22,scheduled_periodic=case!='nonperiodic',unclassified_pid=None,
        leaves={41},parents=set(),owed={},known={41:None},obs={},check=lambda:None,identity=lambda *_:None,
        departure=absent,changed=changed)
    if case=='spent': ctx.receipt['terminal_group_recheck_debits']=1
    try:env[f.name](m,41,7,info,14_000_000)
    except Transition:
        expect(case=='success',case)
        expect(m.obs['terminal_group_recheck']['result']=='original_pinned_absence',case)
        expect(calls==['open','poll','original pinned absence','close'],case)
        expect(ctx.terminal_group_debit is True and ctx.receipt['terminal_group_recheck_debits']==1,case)
    else:
        expect(case!='success','success did not produce a transition')
        if case in ('disabled','untrusted','spent','nonperiodic'):
            expect(calls==[],case)
            expect(ctx.terminal_group_debit is (case=='spent'),case)
            expect(ctx.receipt.get('terminal_group_recheck_debits',0)==int(case=='spent'),case)
        else:
            expect(m.obs['terminal_group_recheck']['result']=='unconfirmed',case)
            expect(ctx.terminal_group_debit is True and ctx.receipt['terminal_group_recheck_debits']==1,case)
            if case=='expired-in-poll': expect(calls==['open','poll','close'],case)
for x in ('success','still-running','invalid-mask','timeout-after-readiness','expired-in-poll','reused','denied','disabled','untrusted','spent','nonperiodic'):scenario(x)
print('READONLY_COLLECTOR_RECHECK_POLICY_CASES=11')
