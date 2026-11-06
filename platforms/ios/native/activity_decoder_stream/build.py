"""Build additive continuous-profile DLL with the existing offline toolchain."""
from pathlib import Path
import runpy

if __name__=='__main__':
    original=Path(__file__).resolve().parent.parent/'activity_decoder/build.py'
    namespace=runpy.run_path(str(original))
    namespace['main'].__globals__['__file__']=str(Path(__file__).resolve())
    namespace['main']()
