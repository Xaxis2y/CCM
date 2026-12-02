import json
from types import SimpleNamespace
import pytest
import ccm_crs_handoff as handoff
import ccm_crs_manager.engine as engine
import ccm_crs_manager.core as core
import ccm_crs_manager.arcpy_adapter as adapter

@pytest.fixture
def sample(tmp_path, monkeypatch):
    root = tmp_path / 'project'; root.mkdir()
    run = tmp_path / 'run'; (run / '00_manifest').mkdir(parents=True); (run / '04_validation').mkdir(); (run / '02_harmonized').mkdir()
    gdb = run / '02_harmonized' / 'harmonized.gdb'; gdb.mkdir()
    source = str(root / 'dem.tif'); output = str(gdb / 'dem')
    record = SimpleNamespace(source_path=source, dataset_id='dem-id', output_name='dem')
    attrs = dict(project_root=str(root), plan_hash='hash', primary_dem=source, aoi='aoi', target_mode='aoi', custom_crs_input='', output_root='output', raster_classification_path='', auto_classify=True, source_crs_path='', exclusions_path='', created_by='step0', clip_enabled=True, clip_buffer_meters=500, datasets=[record], target_crs=SimpleNamespace(fingerprint='x'), exclusions_sha256='a', source_crs_sha256='b', raster_classification_sha256='c')
    plan = SimpleNamespace(**attrs)
    monkeypatch.setattr(engine, 'load_plan', lambda p: plan)
    monkeypatch.setattr(engine, 'create_plan', lambda **kw: plan)
    monkeypatch.setattr(engine, '_action_identity', lambda data: data)
    monkeypatch.setattr(core, 'inventory_identity', lambda data: data)
    monkeypatch.setattr(adapter, 'ArcPyAdapter', lambda: SimpleNamespace(validate_output=lambda *a: SimpleNamespace(passed=True, messages=[], warnings=[])))
    status = dict(status='PASS', downstream_use_allowed=True, plan_hash='hash', run_id='run', promoted_geodatabase=str(gdb))
    results = dict(status='PASS', plan_hash='hash', run_id='run', validations=[dict(dataset_id='dem-id', source_path=source, output_path=output, passed=True, crs_match=True)])
    (run / 'run_status.json').write_text(json.dumps(status))
    (run / '04_validation' / 'validation_results.json').write_text(json.dumps(results))
    arcpy = SimpleNamespace(Exists=lambda p: True, AddMessage=lambda s: None, AddWarning=lambda s: None)
    return root, run, source, output, arcpy

def test_mapping_and_unmapped_input_blocked(sample):
    root, run, source, output, arcpy = sample
    resolve = handoff.load_handoff(str(run), str(root), arcpy)
    assert resolve(source) == output
    assert resolve(output) == output
    with pytest.raises(ValueError, match='not validated'):
        resolve(str(root / 'other.tif'))

def test_block_status_and_wrong_project(sample):
    root, run, source, output, arcpy = sample
    with pytest.raises(ValueError, match='different project'):
        handoff.load_handoff(str(run), str(root / 'other'), arcpy)
    status_path = run / 'run_status.json'
    status = json.loads(status_path.read_text()); status['downstream_use_allowed'] = False
    status_path.write_text(json.dumps(status))
    with pytest.raises(ValueError, match='not approved'):
        handoff.load_handoff(str(run), str(root), arcpy)

def test_missing_output_blocked(sample):
    root, run, source, output, arcpy = sample
    arcpy.Exists = lambda path: path != output
    with pytest.raises(ValueError, match='missing or outside'):
        handoff.load_handoff(str(run), str(root), arcpy)


def test_changed_inventory_is_blocked(sample, monkeypatch):
    root, run, source, output, arcpy = sample
    original = engine.load_plan(None)
    changed = SimpleNamespace(**vars(original))
    changed.datasets = ['changed']
    monkeypatch.setattr(engine, 'create_plan', lambda **kw: changed)
    with pytest.raises(ValueError, match='changed since'):
        handoff.load_handoff(str(run), str(root), arcpy)

def test_changed_output_is_revalidated(sample, monkeypatch):
    root, run, source, output, arcpy = sample
    monkeypatch.setattr(adapter, 'ArcPyAdapter', lambda: SimpleNamespace(validate_output=lambda *a: SimpleNamespace(passed=False, messages=['CRS changed'], warnings=[])))
    resolve = handoff.load_handoff(str(run), str(root), arcpy)
    with pytest.raises(ValueError, match='no longer passes'):
        resolve(source)

def test_mapping_must_match_approved_plan(sample):
    root, run, source, output, arcpy = sample
    path = run / '04_validation' / 'validation_results.json'
    results = json.loads(path.read_text())
    results['validations'][0]['output_path'] = str(run / '02_harmonized' / 'harmonized.gdb' / 'wrong')
    path.write_text(json.dumps(results))
    with pytest.raises(ValueError, match='does not match'):
        handoff.load_handoff(str(run), str(root), arcpy)

def test_console_uses_completed_integrated_report(tmp_path):
    import ccm_step0b_intelligence as step0b
    report = tmp_path / 'report.txt'
    report.write_text('Suggested data\nDEM: selected\n', encoding='utf-8')
    assert step0b._message_report_lines({}, {'txt_report': str(report)}) == ['Suggested data', 'DEM: selected']

# <<< END OF FILE >>>
