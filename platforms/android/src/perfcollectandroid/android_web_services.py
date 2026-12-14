"""Android-owned device services; explicitly attached to the public Web host."""
from types import SimpleNamespace


def attach_android_services(server, adb, process_pattern="appbrand", queries=None):
    from android_queries import AndroidQueries
    from android_targets import AndroidTargetQueries
    from android_applications import AndroidApplications
    queries = queries if queries is not None else AndroidQueries()
    targets = AndroidTargetQueries(lambda: queries)
    apps = AndroidApplications(lambda: adb, lambda: queries)
    server.attach_device_services(context=adb, targets=targets,
        applications=apps.list_device_apps, abort=apps.abort, process_pattern=process_pattern)
    return SimpleNamespace(queries=queries, targets=targets, apps=apps)
