"""Exercise real ArcPy centroid tuples with a controlled offline VWC grid."""
from pathlib import Path
import re
import traceback
import arcpy
import ccm_step2_mobility as m

root=Path(__file__).resolve().parent.parent
project=re.search(r'Scratch project: (.+)',(root/'accuracy_arcgis_results.txt').read_text(encoding='utf-8')).group(1).strip()
log=root/'spatial_moisture_result.txt'
weather=m._weather_mod
original_grid=weather.get_spatial_soil_moisture
original_condition=weather.moisture_vwc_to_condition
original_warning=arcpy.AddWarning
old_add=arcpy.env.addOutputsToMap
warnings=[]
try:
    arcpy.env.addOutputsToMap=False
    weather.get_spatial_soil_moisture=lambda *a,**k: {(0,-79):0.5}
    weather.moisture_vwc_to_condition=lambda value: 'wet'
    arcpy.AddWarning=lambda msg: (warnings.append(str(msg)),original_warning(msg))[-1]
    # All wet local samples should reproduce wet speeds even with global dry.
    output=m.build_speed_surface(project,'TestTank',moisture='dry',use_spatial_moisture=True)
    wet=str(Path(output).with_name('speed_surface_testtank_wet'))
    def speeds(path):
        with arcpy.da.SearchCursor(path,[m.FIELD_SPEED]) as cursor:
            return sorted(row[0] for row in cursor)
    assert not any('Spatial moisture pre-pass failed' in message for message in warnings), warnings
    assert speeds(output)==speeds(wet), (speeds(output),speeds(wet))
    log.write_text('PASS real ArcPy centroid tuple and offline wet grid assignment; local wet reproduces global wet speeds.\n',encoding='utf-8')
except Exception:
    log.write_text('FAIL\n'+traceback.format_exc(),encoding='utf-8')
    raise
finally:
    weather.get_spatial_soil_moisture=original_grid
    weather.moisture_vwc_to_condition=original_condition
    arcpy.AddWarning=original_warning
    arcpy.env.addOutputsToMap=old_add
# <<< END OF FILE >>>
