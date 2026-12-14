"""One local dashboard script for the workbench, history and standalone HTML."""
import json
from pathlib import Path
import re


def dashboard_script(assets_dir):
    """Keep the public app.js URL and script order, without a JS build step."""
    root = Path(assets_dir)
    parts = json.loads((root / 'dashboard_scripts.json').read_text(encoding='utf-8'))
    if (not isinstance(parts, list) or not parts or
            not all(isinstance(s, str) and re.fullmatch(r'[a-z_]+\.js', s) for s in parts)
            or len(parts) != len(set(parts))):
        raise ValueError('Invalid dashboard script manifest')
    return '\n;\n'.join((root / name).read_text(encoding='utf-8') for name in parts)
