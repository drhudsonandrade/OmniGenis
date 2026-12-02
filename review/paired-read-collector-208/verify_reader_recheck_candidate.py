"""Auxiliary full-rebuild proof, not an authorization or a full phase verifier."""
import hashlib,json,select

def need(value, label):
    if not value: raise ValueError(label)

def rows(sample, name, rss_name, budget):
    parts=sample[name]
    need(type(parts) is list and all(type(r['pid']) is int and r['pid']>0
         and type(r['ppid']) is int and r['ppid']>=0 and type(r['start_ticks']) is int and r['start_ticks']>=0
         and type(r['exited']) is bool and type(r['rss_bytes']) is int
         and (r['rss_bytes']==0 if r['exited'] else r['rss_bytes']>0) for r in parts),'row shape or unverified live RSS')
    need(len(parts)==len({r['pid'] for r in parts}) and
         0<=sum(r['rss_bytes'] for r in parts)==sample[rss_name]<=budget,'row duplicates or RSS cap')
    return {r['pid']:r for r in parts}

def group_recheck_receipt(receipt, *, entry_ns, deadline_ns, body_pid, owner_pid, cfg, rss_limit, phase):
    """Run in addition to the ordinary exact phase gate, never as replacement."""
    need(type(receipt) is dict and receipt['failure'] is None and receipt['body_wait4']['pid']==body_pid
         and receipt['body_wait4']['exitcode']==0 and body_pid!=owner_pid,'no positive borrowed custody')
    need(phase in ('before','after') and receipt['readonly_collector_group_recheck'] is True and
         receipt['terminal_group_recheck_enabled'] is True
         and 'split_write_grants' not in receipt,'incorrect collector phase authority flag')
    debit=receipt['terminal_group_recheck_debits']
    need(type(debit) is int and debit in (0,1) and (phase in ('before','after') or debit==0),'invalid group-recheck debit')
    ss=receipt['samples']; matches=[]; replacements=[]
    need(type(ss) is list and len(ss)>1,'no complete scan history')
    for i,s in enumerate(ss):
        need(type(s) is dict and 'helper_remeasurement' not in s,'unexpected collector helper remeasurement')
        if 'terminal_group_replacement' in s: replacements.append(i)
        ps=s.get('incomplete_measurements',[])
        need(type(ps) is list and len(ps)<=2,'bad retained attempt inventory')
        for j,p in enumerate(ps):
            need(type(p) is dict and p.get('complete') is False,'invalid retained attempt')
            rows(p,'members','partial_rss_bytes',rss_limit)
            if 'terminal_group_recheck' in p:
                matches.append((i,s,j,p,ps))
        need('terminal_group_recheck' not in s,'unbound same-scan apparent recovery')
    need(len(matches)==debit and replacements==[i for i,*_ in matches],
         'missing, extra, or duplicate recheck debit or replacement')
    if not matches:return {'count':0,'samples':[]}
    i,s,j,p,ps=matches[0]; proof=p['terminal_group_recheck']
    need(i>0 and j==len(ps)-1 and s['label']=='periodic' and s['complete'] is True and p['complete'] is False
         and 'periodic_remeasurement' not in s and 'helper_remeasurement' not in s
         and not any('unknown_census' in r for r in ps)
         and p['error'].startswith('LeafTransition: pinned leaf departed in bounded group-exit recheck: ')
         and proof['result']=='original_pinned_absence' and proof['group_exit_observed'] is True
         and proof['reason']=='same_group_ready_and_pinned_stat_gone','not an exclusive full replacement')
    pid=proof['pid']; birth=proof['birth']; predecessor=ss[i-1]
    need(s['sequence']==predecessor['sequence']+1 and check_sequence(predecessor)==proof['previous_sequence']
         and predecessor['complete'] is True and pid not in (body_pid,owner_pid)
         and proof['parent']==body_pid,'wrong prior pin or descendant')
    pre=rows(predecessor,'members','rss_bytes',rss_limit)
    interrupted=rows(p,'members','partial_rss_bytes',rss_limit)
    final=rows(s,'members','rss_bytes',rss_limit)
    identities={}
    for group in (pre, *(rows(q,'members','partial_rss_bytes',rss_limit) for q in ps), final):
        for seen_pid, row in group.items():
            ident=(row['ppid'],row['start_ticks'])
            need(identities.setdefault(seen_pid,ident)==ident,'retained census identity changed')
    need(pid in pre and pre[pid]['ppid']==body_pid and pre[pid]['start_ticks']==birth and not pre[pid]['exited']
         and pid in interrupted and interrupted[pid]['ppid']==body_pid and interrupted[pid]['start_ticks']==birth
         and interrupted[pid]['exited'] is True and interrupted[pid]['rss_bytes']==0 and pid not in final
         and body_pid in final and final[body_pid]['ppid']==owner_pid and not final[body_pid]['exited']
         and owner_pid in final and not final[owner_pid]['exited']
         and not any(x['ppid']==pid for group in (pre,interrupted,final) for x in group.values()),'leaf liveness/census invariant')
    drops=s.get('prior_departures',[])
    need(type(drops) is list and all(type(q) is dict and type(q.get('pid')) is int for q in drops)
         and [q for q in drops if q['pid']==pid] == [proof['proof']],
         'replacement did not reprove the original group departure')
    by_pid={q['pid']:q for q in drops}
    need(len(by_pid)==len(drops) and not by_pid.keys() & final.keys(),'duplicate or surviving departure')
    for old_pid in pre.keys()-final.keys():
        old=pre[old_pid]
        q=by_pid.get(old_pid)
        need(type(q) is dict and set(q)=={'pid','ppid','start_ticks','proc_dev','proc_ino',
                         'pin_stat_error','numeric_path_absent'}
             and type(q['ppid']) is int and type(q['start_ticks']) is int
             and q['ppid']==old['ppid'] and q['start_ticks']==old['start_ticks']
             and type(q['proc_dev']) is int and q['proc_dev']>=0
             and type(q['proc_ino']) is int and q['proc_ino']>0
             and q['numeric_path_absent'] is True
             and q['pin_stat_error'] in ('FileNotFoundError','ProcessLookupError'),
             'missing or invalid predecessor departure')
    fresh=s['terminal_group_replacement']
    membership=json.dumps([s['members'],drops],sort_keys=True,separators=(',',':'),allow_nan=False).encode()
    need(type(fresh) is dict and set(fresh)=={'start_ns','end_ns','membership_sha256'}
         and all(type(fresh[k]) is int for k in ('start_ns','end_ns'))
         and p['end_ns']<=fresh['start_ns']<fresh['end_ns']<=s['end_ns']
         and hashlib.sha256(membership).hexdigest()==fresh['membership_sha256'],
         'invalid replacement interval or membership binding')
    mismatch=p['terminal_task_mismatch']
    names=mismatch['task_names']; count=mismatch['task_count']
    need(mismatch['pid']==pid and mismatch['ppid']==body_pid and mismatch['start_ticks']==birth
         and mismatch['leader_exited'] is True and type(count) is int and 0<count<=4096
         and type(names) is list and len(names)==min(count,32)
         and all(type(n) is str and 0<len(n)<=16 and n.isascii() and n.isdecimal() for n in names)
         and len(set(names))==len(names) and names!=[str(pid)],'no earlier mismatch')
    mask=proof['poll_mask']
    need(type(mask) is int and mask & select.POLLIN and not mask & ~(select.POLLIN|select.POLLHUP),'not a group-ready event')
    proof_row=proof['proof']
    need(proof_row==p['transition'] and proof_row==dict(pid=pid,ppid=body_pid,start_ticks=birth,
              proc_dev=proof['proc_dev'],proc_ino=proof['proc_ino'],pin_stat_error=proof_row['pin_stat_error'],numeric_path_absent=True)
         and proof_row['pin_stat_error'] in ('FileNotFoundError','ProcessLookupError'),'no original double absence')
    begin=proof['start_ns']; close=proof['cutoff_ns']; end=s['end_ns']
    interval=cfg['interval_ns']
    need(type(interval) is int and interval>0,'invalid original tick interval')
    next_tick=entry_ns+(1+max(0,(predecessor['end_ns']-entry_ns)//interval))*interval
    need(next_tick<=s['start_ns'],'recheck began before scheduled tick')
    following_tick=next_tick+(1+max(0,(s['start_ns']-next_tick)//interval))*interval
    need(entry_ns <= predecessor['start_ns'] < predecessor['end_ns'] <= s['start_ns'] <= p['start_ns']
         <= begin <= proof['poll_begin_ns'] <= proof['poll_returned_ns'] <= proof['absence_returned_ns']
         < close and proof['absence_returned_ns'] <= p['end_ns'] < end < deadline_ns-cfg['reap_ns']
         and close <= min(begin+5_000_000, s['start_ns']+cfg['max_scan_ns'],
                          predecessor['start_ns']+cfg['max_gap_ns'],deadline_ns-cfg['reap_ns'],following_tick)
         and end-s['start_ns']==s['scan_wall_ns']<=cfg['max_scan_ns']
         and end-predecessor['start_ns']<=cfg['max_gap_ns'],'group readiness or fresh scan escaped original limits')
    return {'count':1,'samples':[{'sample_sequence':s['sequence'],'old_sequence':proof['previous_sequence'],
                                  'pid':pid,'old_pin':proof_row,'observation':proof}]}

def check_sequence(sample):
    n=sample['sequence']; need(type(n) is int and n>0,'invalid predecessor sequence');return n
