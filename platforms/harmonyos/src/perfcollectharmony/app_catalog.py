"""Merge one validated bm label catalog with unchanged running identities."""
from copy import deepcopy

from .sampling import PACKAGE_RE


def merge_label_catalog(running_apps, labels, diagnostics):
    """No queries or process inference. Null labels are still catalog members."""
    diagnostics=diagnostics or {}
    count=diagnostics.get('record_count')
    available=(isinstance(labels,dict) and type(count) is int and 0<=count<=4096
        and count==len(labels) and diagnostics.get('response_output_complete') is True
        and diagnostics.get('status') in ('resolved','partial','unresolved'))
    apps=[{**deepcopy(app),'running':True} for app in running_apps]
    if available:
        known={app['package'] for app in apps}
        for package in labels:
            if package not in known:
                apps.append({'package':package,'pids':[],'foreground':None,'running':False,
                    'source':'bm dump -a -l catalog; no main PID observed'})
                known.add(package)
    for app in apps:
        # Syntax support is distinct from running state or capture readiness.
        supported=len(app['package'])<=256 and PACKAGE_RE.fullmatch(app['package']) is not None
        app['capture_identity_supported']=supported
        app['capture_identity_reason']=None if supported else 'capture_package_syntax_unsupported'
    return {'apps':apps,'listing_scope':'running_and_bm_label_catalog' if available else 'running_only',
        'catalog_count':count if available else None,'running_count':len(running_apps),'listed_count':len(apps),
        'catalog_status':'observed' if available else 'unavailable',
        'catalog_reason':None if available else diagnostics.get('reason') or 'complete_label_catalog_not_available'}

