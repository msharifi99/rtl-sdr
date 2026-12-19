import argparse
import ctypes
import logging
import sys

from aiohttp import web

from .app import App


def kill_children_on_exit():
    """Windows job object: rtl_adsb.exe dies with us even if we are killed hard."""
    if sys.platform != "win32":
        return
    k = ctypes.windll.kernel32
    k.CreateJobObjectW.restype = ctypes.c_void_p
    k.GetCurrentProcess.restype = ctypes.c_void_p
    job = k.CreateJobObjectW(None, None)
    info = (ctypes.c_ubyte * 144)()                       # JOBOBJECT_EXTENDED_LIMIT_INFORMATION (x64)
    ctypes.c_uint32.from_buffer(info, 16).value = 0x2000  # LimitFlags = KILL_ON_JOB_CLOSE
    if not (k.SetInformationJobObject(ctypes.c_void_p(job), 9, info, 144)
            and k.AssignProcessToJobObject(ctypes.c_void_p(job), ctypes.c_void_p(k.GetCurrentProcess()))):
        logging.warning("could not create kill-on-exit job object")


def main():
    ap = argparse.ArgumentParser(prog="python -m server")
    ap.add_argument("--demo", action="store_true", help="force the simulator")
    ap.add_argument("--port", type=int, default=8073)
    ap.add_argument("--host", default="127.0.0.1")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    kill_children_on_exit()
    web.run_app(App(a.demo).make(), host=a.host, port=a.port, print=lambda s: logging.info("AETHER at http://%s:%d", a.host, a.port))


main()
