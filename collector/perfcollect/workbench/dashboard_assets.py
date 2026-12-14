"""One local dashboard script for the workbench, history and standalone HTML."""
import json
from pathlib import Path


# Public names stay flat. Only the manifest determines concatenation order.
_BUNDLE_PATHS = frozenset({
    'app.js',
    'charts/metric_contract.js',
    'charts/chart_viewport.js',
    'charts/platform_charts.js',
    'components/dashboard_controls.js',
    'history/report_model.js',
})
_PUBLIC_ASSETS = {
    path.rsplit('/', 1)[-1]: path for path in (
        *_BUNDLE_PATHS,
        'dashboard_scripts.json',
        'history/report.js',
        'history/report_actions.js',
        'history/report_page_motion.js',
        'styles/style.css',
        'styles/report_page_motion.css',
        'vendor/echarts.min.js',
    )
}


def dashboard_asset(assets_dir, name):
    """Resolve a flat /assets/ name without exposing arbitrary files or paths."""
    if not isinstance(name, str) or name not in _PUBLIC_ASSETS:
        raise ValueError('Invalid dashboard asset')
    return _resolve_asset(Path(assets_dir).resolve(), _PUBLIC_ASSETS[name])


def _resolve_asset(root, relative_path):
    asset = (root / relative_path).resolve()
    if not asset.is_relative_to(root):
        raise ValueError('Invalid dashboard asset location')
    return asset


def dashboard_script(assets_dir):
    """Keep the public app.js URL and script order, without a JS build step."""
    root = Path(assets_dir).resolve()
    manifest = _resolve_asset(root, 'dashboard_scripts.json')
    parts = json.loads(manifest.read_text(encoding='utf-8'))
    if (not isinstance(parts, list) or len(parts) != len(_BUNDLE_PATHS)
            or not all(isinstance(s, str) for s in parts) or set(parts) != _BUNDLE_PATHS):
        raise ValueError('Invalid dashboard script manifest')
    return '\n;\n'.join(
        _resolve_asset(root, path).read_text(encoding='utf-8')
        for path in parts
    )
