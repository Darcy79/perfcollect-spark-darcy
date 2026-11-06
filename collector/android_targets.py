"""Compatibility import for the Android implementation."""
if __package__:
    from .platform_paths import load_android_module
else:
    from platform_paths import load_android_module

load_android_module(__name__)
