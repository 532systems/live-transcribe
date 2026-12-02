"""Entry point: python -m livestory [--config FILE] [--spark1 URL] [--token T] [--fake-llm] [--fake-image] ..."""
from __future__ import annotations

import argparse
import asyncio
import logging
import signal

FAKE_LLM_DELAY_S, FAKE_IMAGE_DELAY_S = 1.0, 4.0     # so that "in progress" is visible on the dashboards


def main():
    p = argparse.ArgumentParser(prog="livestory", description="Story service: a picture per minute, a summary per talk")
    p.add_argument("--config", help="extra TOML file overlaid on config/story.toml and config/story.local.toml")
    p.add_argument("--spark1", metavar="URL",
                   help="base URL of the transcription service, e.g. http://192.168.77.1:8080")
    p.add_argument("--token", help="value of its [stage] token, sent as X-Stage-Token")
    p.add_argument("--fake-llm", action="store_true",
                   help=f"no language model: canned text from the transcript ({FAKE_LLM_DELAY_S:g} s per call)")
    p.add_argument("--fake-image", action="store_true",
                   help=f"no image worker: drawn placeholder pictures ({FAKE_IMAGE_DELAY_S:g} s per picture)")
    p.add_argument("--fake-voice", action="store_true", help="narrate with three tones instead of a voice model")
    p.add_argument("--data-dir", help="where jobs.jsonl is kept (default: data/story)")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")
    for noisy in ("httpx", "httpcore", "websockets"):
        logging.getLogger(noisy).setLevel(logging.WARNING)       # one line per request is too much at -v

    from . import __version__, config as config_mod, preflight
    from .app import App
    from .imaging import FakeImager, ImageWorkerClient
    from .llm import FakeLLM, ChatServer
    from .voice import FakeVoice, VoiceWorkerClient

    overrides: dict = {}
    for section, key, value in (("spark1", "url", args.spark1), ("spark1", "token", args.token),
                                ("storage", "data_dir", args.data_dir)):
        if value is not None:
            overrides.setdefault(section, {})[key] = value
    try:
        cfg = config_mod.load(*([args.config] if args.config else []), overrides=overrides)
    except (OSError, ValueError) as e:
        p.error(str(e))

    llm = FakeLLM(delay=FAKE_LLM_DELAY_S) if args.fake_llm else \
        ChatServer(cfg.llm.url, cfg.llm.model, cfg.llm.temperature, cfg.llm.timeout_s, thinking=cfg.llm.thinking)
    writer = None                                  # a second language model for the synthesis slide, if one is named
    if cfg.synthesis.writer_url and not args.fake_llm:
        writer = ChatServer(cfg.synthesis.writer_url, cfg.synthesis.writer_model, cfg.llm.temperature,
                             cfg.synthesis.timeout_s)
    img = cfg.image
    imager = FakeImager(img.width, img.height, delay=FAKE_IMAGE_DELAY_S) if args.fake_image else \
        ImageWorkerClient(img.url, model_name=img.model_name, width=img.width, height=img.height, steps=img.steps,
                          guidance=img.guidance, timeout_s=img.timeout_s)
    voice = None                                   # narration only when it is switched on (config) or faked
    if args.fake_voice:
        voice = FakeVoice(delay=FAKE_LLM_DELAY_S)
    elif cfg.voice.enabled:
        voice = VoiceWorkerClient(cfg.voice.url, timeout_s=cfg.voice.timeout_s)
    logging.info("livestory %s -> %s (token %s); llm: %s; pictures: %s; narration: %s; state in %s", __version__,
                 cfg.spark1.url, "set" if cfg.spark1.token else "not set", "FAKE" if args.fake_llm else cfg.llm.url,
                 "FAKE (placeholders)" if args.fake_image else cfg.image.url,
                 "FAKE (tones)" if args.fake_voice else f"{cfg.voice.url} (voices in {cfg.path(cfg.voice.voices_dir)})"
                 if voice else "off",
                 cfg.path(cfg.storage.data_dir))

    async def serve():
        # this machine's own checks travel with the heartbeat: the transcription machine shows them on /preflight
        task = asyncio.ensure_future(App(cfg, llm, imager, voice=voice, writer=writer,
                                         preflight=lambda: preflight.report(cfg, serving=True)).run())
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):              # systemd stops the unit with SIGTERM
            loop.add_signal_handler(sig, task.cancel)
        try:
            await task
        except asyncio.CancelledError:
            logging.info("stopped")

    asyncio.run(serve())


if __name__ == "__main__":
    main()
