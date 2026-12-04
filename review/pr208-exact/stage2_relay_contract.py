"""Stage 2 relay protocol, offline qualification only; no socket or credentials."""
import json
import math
import re
import time

READER_CUTOFF_NS = 122_000_000_000
MAX_REQUEST = 16384
MAX_RESPONSE = 16 * 1024 * 1024

def require(ok, message):
    if not ok:
        raise ValueError(message)

def paired_scratch_name(unit):
    match=re.fullmatch(r'omnigenis-ns-offline-([0-9]+-[0-9]+)\.service',unit) if type(unit) is str else None
    require(match is not None,'invalid paired worker unit')
    return 'pair-scratch-ns-'+match.group(1)

def _no_duplicates(items):
    result={}
    for k,v in items:
        require(k not in result,'duplicate field')
        result[k]=v
    return result

def dispatch(raw, *, projection, restrict, invoke, remaining,shared_deadline=False):
    """Accept one bounded route description, then reuse the approved argv guard."""
    require(type(raw) is bytes and 0<len(raw)<=MAX_REQUEST,'invalid request size')
    request=json.loads(raw.decode('utf-8'),object_pairs_hook=_no_duplicates)
    fields={'api_args','timeout_s'}
    if shared_deadline: fields.add('deadline_monotonic_s')
    require(type(request) is dict and set(request)==fields,'invalid request shape')
    args=request['api_args']
    require(type(args) is list and 2<=len(args)<=12 and all(type(x) is str and x and len(x)<=4096 and '\x00' not in x for x in args),'invalid argument shape')
    duration=request['timeout_s']
    require(type(duration) in (int,float) and 0<duration<=60,'invalid client budget')
    if shared_deadline:
        cutoff=request['deadline_monotonic_s']
        received=time.monotonic()
        require(type(cutoff) in (int,float) and received<cutoff<=received+duration,'invalid client deadline')
    def guarded(argv,*,cwd,timeout,env):
        budget=remaining()
        require(type(budget) in (int,float) and 0<budget<=120 and math.isfinite(budget),'relay expired')
        if shared_deadline:
            left=cutoff-time.monotonic()
            require(left>0,'client deadline expired')
            result=invoke(argv,cwd=None,timeout=min(timeout,budget,left),env=None,deadline=cutoff)
            require(time.monotonic()<cutoff,'client deadline expired')
        else:
            result=invoke(argv,cwd=None,timeout=min(timeout,budget),env=None)
        require(type(result) is str and 0<len(result.encode('utf-8'))<=MAX_RESPONSE,'invalid relay response size')
        return result
    return restrict(projection,guarded)([str(projection.GH),'api',*args],cwd=None,timeout=duration,env={})
