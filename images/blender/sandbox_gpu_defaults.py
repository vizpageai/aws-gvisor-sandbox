"""Make Cycles use the sandbox GPU whenever one is attached.

Blender only honours ``scene.cycles.device = 'GPU'`` when a compute backend is
selected and its devices are enabled in the Cycles add-on preferences. A fresh
or ``--factory-startup`` session has neither, so GPU renders silently fell back
to the sandbox's single CPU core: a ChatGPT-driven render left the L4 idle at
0% while three CPU renders crawled. This system startup module, loaded on
every launch including background (-b) and factory-startup sessions, selects
CUDA (proven to render under gVisor's GPU proxy) and enables every GPU of that
type. With no GPU it does nothing.

Startup modules register before Blender enables add-ons, so the Cycles
preferences do not exist yet in register(); the work runs from a persistent
load_post handler, which fires after the startup or .blend file loads and
before any -P script or render.

SANDBOX_BLENDER_GPU_BACKEND=OPTIX tries OptiX first; SANDBOX_BLENDER_GPU=0 opts out.
"""

import os
import sys

import bpy

_PREFERRED_BACKENDS = (
    ("OPTIX", "CUDA") if os.environ.get("SANDBOX_BLENDER_GPU_BACKEND", "").upper() == "OPTIX" else ("CUDA",)
)


def _gpu_present() -> bool:
    return os.path.exists("/dev/nvidiactl") or os.path.exists("/dev/nvidia0")


def _configure() -> str | None:
    addon = bpy.context.preferences.addons.get("cycles")
    if addon is None:
        return None
    prefs = addon.preferences
    for backend in _PREFERRED_BACKENDS:
        try:
            prefs.compute_device_type = backend
        except TypeError:
            continue  # backend not compiled into this build
        prefs.get_devices()
        gpus = [device for device in prefs.devices if device.type == backend]
        if not gpus:
            continue
        for device in prefs.devices:
            device.use = device.type == backend
        return f"{backend}: {', '.join(sorted({device.name for device in gpus}))}"
    return None


_announced = False


@bpy.app.handlers.persistent
def _on_load_post(*_args) -> None:
    global _announced
    try:
        ready = _configure()
    except Exception as exc:  # never break Blender startup
        ready, failure = None, exc
    else:
        failure = None
    if _announced:
        return
    _announced = True
    if failure is not None:
        print(f"sandbox: Cycles GPU setup failed ({failure}); rendering on CPU", file=sys.stderr)
    elif ready:
        print(
            f"sandbox: Cycles GPU ready ({ready}). Set scene.cycles.device = 'GPU' to render on it.",
            file=sys.stderr,
        )
    else:
        print("sandbox: GPU attached but no CUDA/OptiX device found; Cycles renders on CPU", file=sys.stderr)


def register() -> None:
    if os.environ.get("SANDBOX_BLENDER_GPU", "1") == "0" or not _gpu_present():
        return
    if _on_load_post not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_on_load_post)


def unregister() -> None:
    if _on_load_post in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load_post)
