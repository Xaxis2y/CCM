"""Run licensed Step 2/3 checks in the signed-in ArcGIS Python window."""
import contextlib
import os
from pathlib import Path
import runpy
import sys
import traceback
import arcpy

root = Path(__file__).resolve().parent.parent
sys.path.insert(0,str(root))
log_path = root / 'accuracy_arcgis_results.txt'
old_add = arcpy.env.addOutputsToMap
try:
    arcpy.env.addOutputsToMap = False
    with log_path.open('w',encoding='utf-8',buffering=1) as stream, contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
        print('ArcGIS', arcpy.GetInstallInfo()['Version'], flush=True)
        for filename in ('arcpy_smoke_test_step2.py','arcpy_smoke_test_step3.py'):
            print('START',filename,flush=True)
            try:
                module=runpy.run_path(str(root / 'tests' / filename),run_name='licensed_accuracy')
                ok=module['main']()
                print('RESULT',filename,'PASS' if ok else 'FAIL',flush=True)
            except Exception:
                traceback.print_exc()
                print('RESULT',filename,'FAIL',flush=True)
        print('SUITE FINISHED',flush=True)
finally:
    arcpy.env.addOutputsToMap = old_add
print('Review',os.fspath(log_path))
# <<< END OF FILE >>>
