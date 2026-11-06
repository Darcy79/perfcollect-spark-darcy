"""Build a separate continuous-quota DLL; leave both existing DLLs untouched."""
from pathlib import Path
import runpy

if __name__=='__main__':
    namespace=runpy.run_path(str(Path(__file__).resolve().parents[1]/'activity_decoder/build.py'))
    namespace['main'].__globals__['__file__']=str(Path(__file__).resolve())
    namespace['main']()
