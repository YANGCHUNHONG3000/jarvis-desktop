"""SoundCard/WASAPI discovery only. Main thread owns COM; never opens audio."""
from hashlib import sha256
import json
import os
import sys
import time


def snapshot(sc):
    endpoints=[];present=[]
    for method in (sc.default_microphone,sc.default_speaker):
        try:
            device=method();identifier=device.id;name=device.name
        except (RuntimeError,OSError):identifier=name=None
        present.append(bool(identifier));endpoints.append((identifier,name))
    signature=sha256(json.dumps(endpoints,ensure_ascii=False).encode()).hexdigest()
    return dict(schema=1,signature=signature,ready=all(present),input_present=present[0],output_present=present[1])


def main():
    try:
        # Python 3.12 supports nonblocking Windows pipes. Keep discovery and COM
        # lifetime on the main thread, with no blocking stdin-reader at import.
        descriptor=sys.stdin.fileno();os.set_blocking(descriptor,False)
        from importlib.metadata import version
        if version('SoundCard')!='0.4.6':raise ValueError('voice_device_monitor_version')
        import soundcard as sc
        while True:
            try:command=os.read(descriptor,64)
            except BlockingIOError:command=None
            if command==b'' or command is not None and b'close' in command:break
            value=snapshot(sc);print(json.dumps(value),flush=True);time.sleep(.75)
    except Exception:
        print(json.dumps(dict(schema=1,error='voice_device_monitor_unavailable')),flush=True)
        return 1
    return 0

if __name__=='__main__':raise SystemExit(main())
