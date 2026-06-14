"""ContentOps — niche scraper, viral signal engine, and script factory."""
__version__ = "0.1.0"

# 2026-05-28 — GLOBAL SUBPROCESS WINDOW SILENCER. Operator complaint:
# "i can still see the pops up cmd and powershell that they are executed by
#  my backend."  When ContentOps Python (often launched via pythonw.exe from
# a wscript-invisible scheduled task) spawns a console-subsystem child like
# ffmpeg / git / edge-tts / npx / whisper / yt-dlp, Windows allocates a NEW
# console for that child — even though the parent has no console attached.
# silent_io.install() monkey-patches subprocess.Popen.__init__ to OR in the
# CREATE_NO_WINDOW flag on every call, suppressing those window allocations.
# Safe to import multiple times; no-op on non-Windows.
try:
    from .silent_io import install as _install_silent_io
    _install_silent_io()
except Exception:
    # Never break package import on the silencer — visible windows are
    # ugly but recoverable; an import failure here would be fatal.
    pass
