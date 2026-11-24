"""Pure decision rules: Q(S) is tested before selecting an operation."""
def release_plan(*, ready: bool, dependency_ready: bool, python: bool):
    return [
        ('checkout', not ready),
        ('dependencies', not ready and (not python or not dependency_ready)),
        ('build', not ready and not python),
    ]

def activation_plan(*, config_matches: bool, active: bool, healthy: bool):
    if not config_matches: return 'restart'
    if not active: return 'start'
    if not healthy: return 'restart'
    return 'skip'
