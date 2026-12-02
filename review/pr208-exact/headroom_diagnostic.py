"""Required busy-admission predicate plus diagnostic evidence; false refuses release."""
def evaluate(sample,h):
    flags={
        'exact_two_members': sample['member_count']==2,
        'no_partial_measurements': not sample.get('incomplete_measurements'),
        'no_prior_departures': not sample.get('prior_departures'),
        'minimum_child_progress': h['last_units']-h['first_units']>=2,
    }
    h['decisive_observation']={
        **flags,
        'member_count':sample['member_count'],
        'partial_count':len(sample.get('incomplete_measurements') or ()),
        'departure_count':len(sample.get('prior_departures') or ()),
        'child_progress_units':h['last_units']-h['first_units'],
        'scan_wall_ns':sample['end_ns']-sample['start_ns'],
        'scan_cpu_ns':sample['scan_cpu_ns'],
    }
    return all(flags.values())
