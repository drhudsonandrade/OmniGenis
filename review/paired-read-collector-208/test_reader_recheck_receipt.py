import copy, hashlib, json, select
from verify_reader_recheck_candidate import group_recheck_receipt as check
def member(pid, ppid, birth, exited=False):
    return dict(pid=pid,ppid=ppid,start_ticks=birth,exited=exited,rss_bytes=0 if exited else 4096)
owner, body, leaf = member(10,1,20), member(22,10,30), member(41,22,40)
exited=member(41,22,40,True)
departure=dict(pid=41,ppid=22,start_ticks=40,proc_dev=5,proc_ino=9,numeric_path_absent=True,pin_stat_error='FileNotFoundError')
probe=dict(pid=41,parent=22,birth=40,proc_dev=5,proc_ino=9,previous_sequence=1,start_ns=211000000,cutoff_ns=215000000,
    poll_begin_ns=211020000,poll_returned_ns=212000000,absence_returned_ns=213000000,result='original_pinned_absence',
    group_exit_observed=True,reason='same_group_ready_and_pinned_stat_gone',poll_mask=select.POLLIN,proof=departure)
interrupted=dict(complete=False,start_ns=210020000,end_ns=213100000,members=[owner,body,exited],partial_rss_bytes=8192,
    terminal_group_recheck=probe,transition=departure,error='LeafTransition: pinned leaf departed in bounded group-exit recheck: 41',
    terminal_task_mismatch=dict(pid=41,ppid=22,start_ticks=40,leader_exited=True,task_count=2,task_names=['41','44']))
pre=dict(sequence=1,label='periodic',complete=True,start_ns=110000000,end_ns=111000000,members=[owner,body,leaf],rss_bytes=12288)
final=dict(sequence=2,label='periodic',complete=True,start_ns=210000000,end_ns=221000000,scan_wall_ns=11000000,members=[owner,body],
    rss_bytes=8192,incomplete_measurements=[interrupted],prior_departures=[departure])
final['terminal_group_replacement']=dict(start_ns=214000000,end_ns=219000000,
    membership_sha256=hashlib.sha256(json.dumps([[owner,body],[departure]],sort_keys=True,
                 separators=(',',':'),allow_nan=False).encode()).hexdigest())
r=dict(readonly_collector_group_recheck=True,failure=None,body_wait4=dict(pid=22,exitcode=0),terminal_group_recheck_enabled=True,terminal_group_recheck_debits=1,samples=[pre,final])
kw=dict(entry_ns=10000000,deadline_ns=500000000,body_pid=22,owner_pid=10,
    cfg=dict(interval_ns=100000000,max_scan_ns=150000000,max_gap_ns=200000000,reap_ns=25000000),rss_limit=100000,phase='before')
assert check(r,**kw)['count']==1
def refuse(edit, **extra):
    rr=copy.deepcopy(r)
    edit(rr,rr['samples'][1],rr['samples'][1]['incomplete_measurements'][0]['terminal_group_recheck'])
    try: check(rr,**dict(kw,**extra))
    except ValueError: return
    raise AssertionError('accepted invalid receipt')
refuse(lambda r,s,p:s.update(prior_departures=[]))
refuse(lambda r,s,p:s.update(prior_departures=[p['proof'],p['proof']]))
refuse(lambda r,s,p:s.update(prior_departures=[dict(p['proof'],proc_ino=99)]))
refuse(lambda r,s,p:p.update(poll_mask=select.POLLERR))
refuse(lambda r,s,p:s.update(periodic_remeasurement={}))
refuse(lambda r,s,p:r.update(terminal_group_recheck_debits=0))
refuse(lambda r,s,p:p.update(previous_sequence=2))
refuse(lambda r,s,p:s.update(members=s['members']+[member(41,22,41)],rss_bytes=12288))
refuse(lambda r,s,p:None,phase='green')
x=copy.deepcopy(r)
x['samples'][1].pop('incomplete_measurements')
x['samples'][1].pop('terminal_group_replacement')
x['terminal_group_recheck_debits']=0
assert check(x,**kw)['count']==0
refuse(lambda r,s,p:r.update(readonly_collector_group_recheck=False))


refuse(lambda r,s,p:r.update(split_write_grants=[{}]))
refuse(lambda r,s,p:r.update(split_write_grants=[]))
refuse(lambda r,s,p:s.update(end_ns=213100000,scan_wall_ns=3100000))
refuse(lambda r,s,p:s.update(end_ns=221000000),deadline_ns=246000000)
try: check(dict(x,split_write_grants=[]),**kw)
except ValueError: pass
else: raise AssertionError('accepted writer trace at zero debit')
refuse(lambda r,s,p:s.pop('terminal_group_replacement'))
refuse(lambda r,s,p:s['terminal_group_replacement'].update(start_ns=213000000))
refuse(lambda r,s,p:s['terminal_group_replacement'].update(end_ns=214000000))
refuse(lambda r,s,p:s['terminal_group_replacement'].update(membership_sha256='0'*64))
print('PASS_READER_RECHECK_RECEIPT=21')
