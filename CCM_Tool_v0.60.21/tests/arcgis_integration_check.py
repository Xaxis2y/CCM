import os,sys,traceback,importlib.machinery,importlib.util
from pathlib import Path
root = str(Path(__file__).resolve().parent.parent)
log_path = os.path.join(root, 'integration_arcgis_check.txt')
lines=[]
def log(s):
    lines.append(str(s)); Path(log_path).write_text('\n'.join(lines)+'\n',encoding='utf-8')
try:
    import arcpy
    sys.path.insert(0,root)
    log('ArcGIS Pro: '+str(arcpy.GetInstallInfo().get('Version')))
    from ccm_version import TOOLBOX_FILENAME
    p=os.path.join(root,TOOLBOX_FILENAME)
    loader=importlib.machinery.SourceFileLoader('ccm_toolbox_check',p)
    spec=importlib.util.spec_from_loader(loader.name,loader)
    module=importlib.util.module_from_spec(spec); loader.exec_module(module)
    tb=module.Toolbox(); names=[cls().__class__.__name__ for cls in tb.tools]
    log('Tool classes: '+repr(names))
    assert 'CCMCRSScanAndPlan' in names and 'CCMCRSExecuteAndValidate' in names
    ps=module.CCMStep1SetupTool().getParameterInfo()
    assert len(ps)>27 and ps[27].name=='crs_manager_run'
    log('PASS toolbox loads integrated CRS steps and Step 1 parameter')
    from ccm_crs_handoff import load_handoff
    project=r'C:\Users\Son\Documents\CCM_Tool\Root_Folder_CCM_Ottawa'
    run=r'C:\Users\Son\Documents\CCM_Tool\Root_Folder_CCM_Ottawa_CCM_Output\CCM_CRS_Manager_v0_2_2_20261202_175116_19f3e0cf'
    import json
    report=json.loads(Path(run,'04_validation','validation_results.json').read_text(encoding='utf-8'))
    resolver=load_handoff(run,project,arcpy)
    src=next(v['source_path'] for v in report['validations'] if v['family']=='RASTER' and v['passed'])
    dst=resolver(src)
    assert arcpy.Exists(dst)
    log('PASS Ottawa validated raster mapping: '+src+' -> '+dst)
    log('PASS read-only ArcGIS integration checks')
except BaseException:
    log('FAIL '+traceback.format_exc())
    raise
print('\n'.join(lines))
