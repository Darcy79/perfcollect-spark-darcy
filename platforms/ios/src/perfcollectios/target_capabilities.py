"""Conservative process attribution shared by preflight, events and capability cards."""


def attribution(bundle_id=None):
    return {"scope": "application_process", "owner_bundle_id": bundle_id,
            "mini_program_id": None, "mini_program_attribution": "unsupported",
            "render_process_id": None, "render_process_attribution": "unknown",
            "mini_program_switch_detection": "unavailable",
            "reason": "Bundle/PID/sysmon snapshots do not identify a mini program or prove renderer ownership"}


TARGET_POLICIES = ("debuggable_memory", "sysmon_observe")


def capabilities(policy="debuggable_memory"):
    observe = policy == "sysmon_observe"
    return {"target_policy": policy,
            "development_app": {"state": "implemented_device_unverified",
                "requires": "running target, schema and device gates" if observe else "running target with is_debuggable=True, schema and device gates"},
            "store_host": {"state": "system_authorized_observation_unverified" if observe else "blocked_when_not_debuggable",
                "real_device_tested": False,
                "reason": "Only actual sysmon rows establish visibility; no task access or debug attach" if observe else "Debuggable memory policy retains its explicit gate; select sysmon_observe for ordinary service observation"},
            "mini_program": {"state": "unsupported_attribution",
                "reason": "No verified mini-program ID, renderer ownership or switch signal in selected SDK schema"},
            "attribution": attribution(),
            "restart_policy": "PID/instance change fails session; caller starts a new session",
            "manual_context_policy": "Caller may record a test episode separately; annotation is not measured attribution"}
