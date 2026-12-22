"""Standalone offline plugin host. Exchange only audio, explicit plugin state and JSON."""
import base64
import json
from pathlib import Path
import sys

import numpy as np
import pedalboard as pb


def perform(request):
    if request["action"] == "scan":
        paths = list(pb.VST3Plugin.installed_plugins)
        if sys.platform == "darwin":
            paths.extend(pb.AudioUnitPlugin.installed_plugins)
        return sorted(set(map(str, paths)), key=str.casefold)
    configure = request["action"] == "editor"
    if not configure:
        audio = np.load("audio.npy", allow_pickle=False)
    chain = request["chain"]
    for item in chain:
        if item.get("off") and not configure:
            continue
        effect = pb.load_plugin(item["path"])
        if not effect.is_effect:
            raise ValueError("Effect required")
        if item.get("state"):
            effect.raw_state = base64.b64decode(item["state"], validate=True)
        if configure:
            effect.show_editor()
        else:
            # process(reset=True) drains buffered frames and compensates the reported delay.
            result = effect.process(audio.T.copy(), request["sr"], buffer_size=1024, reset=True)
            if result.size != audio.size or not np.all(np.isfinite(result)):
                raise ValueError("Plugin returned invalid audio")
            audio = result.reshape(audio.shape[1], -1).T.copy()
            item["latency"] = effect.reported_latency_samples
        item["state"] = base64.b64encode(effect.raw_state).decode()
    if not configure:
        np.save("result.npy", audio, allow_pickle=False)
    return chain


if __name__ == "__main__":
    try:
        response = {"result": perform(json.loads(Path("request.json").read_text("utf8")))}
    except Exception as exc:
        response = {"error": str(exc)}
    Path("response.json").write_text(json.dumps(response), "utf8")
