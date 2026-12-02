import sys, importlib.abc
class BlockArcPy(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'arcpy' or fullname.startswith('arcpy.'):
            raise ImportError('ArcPy disabled for portable tests')
sys.meta_path.insert(0, BlockArcPy())
import pytest
raise SystemExit(pytest.main(['tests', '-q', '--disable-warnings', '--maxfail=3']))
# <<< END OF FILE >>>
