"""Offline busy scan calibration. No permission or policy decisions."""
def wait_for_overlap(units, first, check, *, now, pause, cutoff):
    # Called between the two existing membership observations. Anchor deadline
    # before waiting; no retry, new supervisor phase, or clock budget.
    start=check()
    limit=min(cutoff,start+8_000_000)
    while True:
        observed=units()
        end=check()
        left=limit-end
        if observed-first>=2 or left<=0:
            break
        pause(min(500_000,left)/1e9)
    if end>limit and observed-first>=2:
        raise ValueError('progress first observed outside bounded overlap window')
    return {'start_ns':start,'end_ns':end,'cutoff_ns':limit,'units_before_left':first,
            'observed_units':observed,'elapsed_ns':end-start}
