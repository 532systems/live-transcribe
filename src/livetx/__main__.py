"""Entry point: python -m livetx [--config FILE] [--file AUDIO] [--host H] [--port P] ..."""
from __future__ import annotations

import argparse
import logging
import os
import threading
import time
import warnings


def main():
    p = argparse.ArgumentParser(prog="livetx", description="Live transcription service")
    p.add_argument("--config", help="extra TOML file overlaid on config/default.toml and config/local.toml")
    p.add_argument("--file", help="replay this WAV/FLAC/MP3 instead of capturing from the microphones")
    p.add_argument("--speed", type=float, help="file replay speed (1.0 = real time)")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--language", choices=("de", "en", "auto"))
    p.add_argument("--chunk-ms", type=int, choices=(320, 560, 1120))
    p.add_argument("--final-model", help='"none", "parakeet-tdt-0.6b-v3" or "canary-1b-v2"')
    p.add_argument("--data-dir")
    p.add_argument("--autostart", metavar="TITLE", help="start a session as soon as the models are loaded")
    p.add_argument("--exit-when-stopped", action="store_true",
                   help="exit after the first session stops (file replay stops at end of file)")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")
    warnings.filterwarnings("ignore")
    for name, value in (("HF_HUB_OFFLINE", "1"), ("TRANSFORMERS_OFFLINE", "1"), ("HF_DATASETS_OFFLINE", "1"),
                        ("WANDB_MODE", "disabled")):
        os.environ.setdefault(name, value)             # nothing at runtime may reach for the network
    for name in ("RANK", "ONE_LOGGER_EXPORTER_CONFIG_PATH"):
        os.environ.pop(name, None)                     # keeps NeMo's OneLogger hooks without an exporter

    from . import config as config_mod
    overrides: dict = {}

    def put(section, key, value):
        if value is not None:
            overrides.setdefault(section, {})[key] = value

    if args.file:
        put("audio", "source", "file")
        put("audio", "file", os.path.abspath(args.file))
    put("audio", "file_speed", args.speed)
    put("server", "host", args.host)
    put("server", "port", args.port)
    put("asr", "language", args.language)
    put("asr", "chunk_ms", args.chunk_ms)
    put("asr", "final_model", args.final_model)
    put("storage", "data_dir", args.data_dir)
    cfg = config_mod.load(*([args.config] if args.config else []), overrides=overrides)
    if cfg.server.host not in ("127.0.0.1", "localhost", "::1") and not cfg.stage.token:
        # other machines can reach the service: the endpoints that store pictures and summaries need the token
        p.error(f'[server] host = "{cfg.server.host}" makes the service reachable from other machines; '
                'set [stage] token = "..." in config/local.toml first')

    import uvicorn
    from .engine import Engine
    from .server import create_app

    engine = Engine(cfg)
    app = create_app(engine)
    server = uvicorn.Server(uvicorn.Config(app, host=cfg.server.host, port=cfg.server.port, log_level="warning"))

    def supervise():
        watched = None                                   # the session this run started or found running
        while not server.should_exit:
            time.sleep(0.2)
            if engine.error:
                logging.error("giving up: %s", engine.error)
                server.should_exit = True
            if watched is None and engine.session is not None:
                watched = engine.session
            if watched is None and args.autostart is not None and engine.ready:
                engine.start_session(args.autostart)
                watched = engine.session
            if args.exit_when_stopped and watched is not None and watched.stopped.is_set():
                server.should_exit = True

    if args.autostart is not None or args.exit_when_stopped:
        threading.Thread(target=supervise, daemon=True).start()
    logging.info("serving on http://%s:%d  (audience: /  operator: /operator)", cfg.server.host, cfg.server.port)
    server.run()


if __name__ == "__main__":
    main()
