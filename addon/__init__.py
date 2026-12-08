# SPDX-License-Identifier: GPL-3.0-or-later
import bpy

from . import session, settings, ui, weather, weather_ui
from .native import Core

_draw = None
_weather_draw = None
_handlers = (bpy.app.handlers.load_post, bpy.app.handlers.undo_post, bpy.app.handlers.redo_post)


def register():
    global _draw, _weather_draw
    for cls in (*settings.CLASSES, *weather_ui.CLASSES, *ui.CLASSES):
        bpy.utils.register_class(cls)
    bpy.types.Object.rf_settings = bpy.props.PointerProperty(type=settings.RFSettings)
    bpy.types.Object.rf_weather = bpy.props.PointerProperty(type=weather_ui.RFWeatherControls)
    session.core = Core()
    session.reset()
    for handlers in _handlers:
        handlers.append(session.reset)
        handlers.append(weather.reset)
    bpy.app.handlers.save_pre.append(session.save_pre)
    bpy.app.timers.register(session.tick, first_interval=0.08, persistent=True)
    bpy.app.timers.register(weather.tick, first_interval=0.15, persistent=True)
    if not bpy.app.background:
        _draw = bpy.types.SpaceView3D.draw_handler_add(ui.draw_guides, (), "WINDOW", "POST_VIEW")
        _weather_draw = bpy.types.SpaceView3D.draw_handler_add(weather_ui.draw_guides, (), "WINDOW", "POST_VIEW")


def unregister():
    global _draw, _weather_draw
    if _weather_draw is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_weather_draw, "WINDOW")
        _weather_draw = None
    if _draw is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_draw, "WINDOW")
        _draw = None
    if bpy.app.timers.is_registered(session.tick):
        bpy.app.timers.unregister(session.tick)
    if bpy.app.timers.is_registered(weather.tick):
        bpy.app.timers.unregister(weather.tick)
    for handlers in _handlers:
        handlers.remove(session.reset)
        handlers.remove(weather.reset)
    bpy.app.handlers.save_pre.remove(session.save_pre)
    if session.core is not None:
        session.core.close()
        session.core = None
    session.reset()
    weather.reset()
    del bpy.types.Object.rf_settings
    del bpy.types.Object.rf_weather
    for cls in reversed((*settings.CLASSES, *weather_ui.CLASSES, *ui.CLASSES)):
        bpy.utils.unregister_class(cls)
