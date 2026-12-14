"""Integration tests."""

if "." in __name__:
    from .. import _bootstrap
else:  # unittest discover -s tests
    import _bootstrap
