"""Finder layout for dmgbuild. The signed app keeps its actual bundle name."""
from pathlib import Path

app = Path(defines["app"])
files = [str(app)]
symlinks = {"Applications": "/Applications"}
window_rect = ((220, 160), (640, 400))
background = defines["background"]
icon_locations = {app.name: (155, 203), "Applications": (485, 203)}
icon_size = 112
text_size = 14
show_status_bar = False
show_tab_view = False
show_toolbar = False
show_pathbar = False
show_sidebar = False
default_view = "icon-view"
format = "UDZO"
