"""Optional model lookup for the preparation device list."""
import time


def populate_models(rows, cache, lookup):
    online = {row['serial'] for row in rows if row['state'] == 'device'}
    for serial in cache.keys() - online:
        del cache[serial]
    # Limit discovery latency to one metadata query per refresh.
    queried = False
    now = time.monotonic()
    for row in rows:
        serial = row['serial']
        if serial not in online or row.get('model'):
            continue
        model, retry_at = cache.get(serial, (None, 0))
        if not model and now >= retry_at and not queried:
            queried = True
            try:
                model = lookup(serial)
            except Exception:
                model = None  # Optional metadata must not hide a connected phone.
            model = model.strip() if isinstance(model, str) else None
            if not model or len(model) > 100 or model == serial or not model.isprintable():
                model = None
            cache[serial] = (model, now + 60)
        row['model'] = model
    return rows
