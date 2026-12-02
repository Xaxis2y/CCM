"""Analytical references and invariants independent of geoprocessing."""
import math
import pytest
import ccm_step2_mobility as m

def test_wheeled_vehicle_code_is_preserved():
    assert m.parse_vehicle_record({'name': 'Truck', 'locomotion_type': '0'}).locomotion_type == 0
    assert m.parse_vehicle_record({'name': 'Tank', 'locomotion_type': '1'}).locomotion_type == 1

@pytest.mark.parametrize('degrees,percent', [(0,0),(45,100),(30,100/math.sqrt(3))])
def test_slope_unit_reference(degrees, percent):
    assert m._slope_to_percent(degrees, 'degrees') == pytest.approx(percent)

def test_hand_calculated_limits_and_monotonicity():
    # Vehicle gradient limit 50%, full speed through 30%, half at 40%.
    assert [m.slope_factor(s,50) for s in (0,30,40,50,60)] == [1,1,.5,0,0]
    table={'CL': (20,40,60)}
    assert m.soil_factor('CL','moist',20,60,table) == .5
    values=[m.soil_factor('CL','moist',20,60,{'CL':(r,r,r)}) for r in range(0,101)]
    assert values == sorted(values)
    assert m.combine_speed(80,1,.8,.5,1,1,1,'dry') == 40
    assert m.combine_speed(80,1,.8,.5,1,1,0,'dry') == 0

def test_smg_area_accounting_matches_classification():
    # At a raised NO GO threshold, the GO category must not double count.
    pairs=[(0,10),(35,20),(50,30),(70,40)]
    smg=m.compute_speed_made_good(pairs,go_threshold=60,max_road_spd_kph=80)
    assert smg['pct_nogo'] == 60
    assert smg['pct_go'] == 40
    assert sum(smg[k] for k in ('pct_nogo','pct_restricted','pct_go')) == 100
    assert smg['mean_speed_kmh'] == 70
    standard=m.compute_speed_made_good([(0,10),(20,30),(60,60)],max_road_spd_kph=80)
    assert standard['mean_speed_kmh'] == pytest.approx(46.7)
    assert standard['median_speed_kmh'] == 60
    assert all(a[1]>=b[1] for a,b in zip(standard['cdf'],standard['cdf'][1:]))

def test_probability_respects_known_blocks_missing_evidence_and_threshold():
    args=('GW','dry',10,30,0,50)
    assert m.compute_stochastic_go(*args,fixed_factor=0) == 0
    assert m.compute_stochastic_go('UNKNOWN','dry',10,30,0,50) is None
    assert m.compute_stochastic_go('GW','dry',10,30,None,50) is None
    assert m.compute_stochastic_go(*args,rci_cv=0,slope_cv=0,max_speed=80,fixed_factor=.5,go_threshold=40) == 0
    assert m.compute_stochastic_go(*args,rci_cv=0,slope_cv=0,max_speed=80,fixed_factor=.5,go_threshold=39) == 1

@pytest.mark.parametrize('count',[0,-1,1.5,True])
def test_invalid_trial_count_is_rejected(count):
    with pytest.raises(ValueError):
        m.compute_stochastic_go('GW','dry',10,30,0,50,n_trials=count)

# <<< END OF FILE >>>
