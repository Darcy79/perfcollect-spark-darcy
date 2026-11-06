from pathlib import Path
import runpy
if __name__=='__main__':
    namespace=runpy.run_path(str(Path(__file__).resolve().parent.parent/'activity_decoder/build.py'))
    namespace['main'].__globals__['__file__']=__file__
    namespace['main']()
