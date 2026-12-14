"""Keep the original WebServer import and the workbench module identical."""
import sys

from perfcollect.workbench import web as _web

sys.modules[__name__] = _web
