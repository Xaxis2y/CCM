import sys,os,tempfile,traceback,importlib.util,importlib.machinery
from pathlib import Path
import arcpy
root=str(Path(__file__).resolve().parent.parent)
sys.path.insert(0,root)
resultfile=os.path.join(root,'arcgis_end_to_end_result.txt')
messages=[]
def log(msg):
    messages.append(str(msg)); Path(resultfile).write_text('\n'.join(messages)+'\n',encoding='utf-8'); print(msg)
try:
    import numpy as np
    testroot=tempfile.mkdtemp(prefix='ccm_integration_',dir=root)
    project=os.path.join(testroot,'project'); os.makedirs(os.path.join(project,'01_Input_Data'))
    loader=importlib.machinery.SourceFileLoader('fixture_step1',os.path.join(root,'tests','arcpy_smoke_test_step1.py'))
    spec=importlib.util.spec_from_loader(loader.name,loader); fx=importlib.util.module_from_spec(spec); loader.exec_module(fx)
    extent,soil,veg,slope,hydro=fx.build_fixtures(os.path.join(project,'01_Input_Data'))
    dem=os.path.join(project,'01_Input_Data','dem.tif')
    arcpy.NumPyArrayToRaster(np.ones((30,30),dtype='float32')*100,arcpy.Point(0,0),10,10).save(dem)
    arcpy.management.DefineProjection(dem,arcpy.SpatialReference(32618))
    log('Synthetic project '+project)
    from ccm_crs_manager.engine import step0_scan,execute_plan
    from ccm_crs_manager.arcpy_adapter import ArcPyAdapter
    adapter=ArcPyAdapter()
    plan=step0_scan(project_root=project,adapter=adapter,primary_dem=dem,aoi=extent,target_mode='auto')
    log('Plan: '+str(plan.status)+' blockers='+str(plan.blockers))
    assert not plan.blockers
    result=execute_plan(plan.plan_json,'integration test','Reviewed synthetic fixture plan',adapter=adapter)
    log('CRS result: '+str(result.status))
    assert result.status in ('PASS','PASS_WITH_WARNINGS')
    from ccm_crs_handoff import load_handoff
    resolve=load_handoff(result.run_root,project,arcpy)
    for source in [extent,soil,veg,slope,hydro,dem]:
        assert arcpy.Exists(resolve(source))
    log('PASS all synthetic spatial inputs mapped')
    import ccm_project_config as cfg
    import ccm_step1_setup as step1
    cfg.run_tool(step1.CCMStep1SetupTool(),fx._FakeMessages(), project_root=project,
        extent_fc=extent,dem_raster=dem,slope_regions_fc=slope,soil_moisture='wet',
        soil_gap_fill='Smart (auto)',soil_preproc_fc=soil,veg_preproc_fc=veg,
        hydro_fcs=[hydro],vehicle_csv=os.path.join(root,'Vehicle_Data','Vehicles_Can.csv'),
        crs_manager_run=result.run_root)
    c=cfg.load_config(project)
    log('Step 1 active soil: '+str(c.get('soil_fc')))
    assert os.path.normcase(c['soil_fc'])==os.path.normcase(resolve(soil))
    assert os.path.normcase(c['veg_fc'])==os.path.normcase(resolve(veg))
    assert os.path.normcase(c['slope_fc'])==os.path.normcase(resolve(slope))
    log('PASS Step 1 uses validated inputs without repeat reprojection')
    import ccm_step2_mobility as step2
    out=step2.build_speed_surface(project,'M1',moisture='wet')
    assert arcpy.Exists(out) and int(arcpy.management.GetCount(out)[0])>0
    log('PASS Step 2 mobility output: '+str(out))
except BaseException:
    log('FAIL '+traceback.format_exc())
    raise
