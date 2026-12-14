import argparse
import asyncio
import json
import logging
import os
import random
import re
import time

import spotipy
from spotipy.oauth2 import SpotifyOAuth

try:
    from systemd import journal
except ImportError:
    journal = None

from app.config_server import LAST_TAG_FILE
from app.server import run_server
from app.track_manager import TrackManager

logger = logging.getLogger("guguto-player")
logger.propagate = False

if journal:
    logger.addHandler(journal.JournaldLogHandler())
else:
    handler = logging.StreamHandler()
    formatter = logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    )
    handler.setFormatter(formatter)
    logger.addHandler(handler)

logger.setLevel(logging.INFO)


def get_type(uri: str | list[str]) -> str | None:
    if isinstance(uri, list):
        return "list"

    tag_reg = re.compile(
        r"^spotify[:](?P<type>(?:track|album|playlist|show))?[:](?P<id>.*)$"
    )
    m = tag_reg.match(uri)
    if m:
        md = m.groupdict()
        return md["type"]
    return None


class PlayRequest:
    def __init__(self, source, plan: dict):
        self.source = source
        self.autoplay = plan.get("autoplay", False)
        self.shuffle = plan.get("shuffle", False)
        self.pieces = plan.get("pieces")
        self.track_info = plan.get("track_info")


def _enrich_current_track_info(sp, current_track_info: dict):
    """Overlay the live Spotify "now playing" metadata onto current_track_info."""
    track = sp.current_user_playing_track()
    if track and track.get("item"):
        item = track["item"]
        current_track_info["name"] = item.get("name")
        artists = item.get("artists", [])
        current_track_info["artist"] = ", ".join([a["name"] for a in artists])

        album = item.get("album", {})
        images = album.get("images", [])
        if images:
            current_track_info["image"] = images[0].get("url")


def _start_piece(sp, device_id, piece: dict):
    """Start a single piece. Returns when playback has been requested."""
    t = get_type(piece["uri"])
    if t in ["playlist", "album", "show"]:
        offset = piece.get("offset", 0)
        sp.start_playback(
            device_id=device_id,
            context_uri=piece["uri"],
            offset={"position": offset},
        )
    else:
        sp.start_playback(device_id=device_id, uris=[piece["uri"]])


async def _wait_until_stopped(sp, poll_delay: float, startup_timeout: float = 10.0):
    """Block until the current playback finishes naturally.

    Used to chain pieces in autoplay mode. The task is cancelled by the player
    worker when a new request arrives, which interrupts the sleep below.
    """
    waited = 0.0
    started = False
    while waited < startup_timeout:
        playback = sp.current_playback()
        if playback and playback.get("is_playing"):
            started = True
            break
        await asyncio.sleep(poll_delay)
        waited += poll_delay

    if not started:
        return

    while True:
        playback = sp.current_playback()
        if not playback or not playback.get("is_playing"):
            return
        await asyncio.sleep(poll_delay)


async def _play_sequence(
    pieces: list[dict],
    shuffle: bool,
    sp,
    device_id,
    current_track_info: dict,
    poll_delay: float,
):
    """Play every piece in the list, one after another (autoplay).

    Consecutive track pieces are handed to Spotify in a single call so it
    auto-advances gaplessly; album/show/playlist pieces are played as a
    context. After each segment we wait for it to finish before starting the
    next one (unless it is the last segment).
    """
    pieces = list(pieces)
    if shuffle and len(pieces) > 1:
        pieces = random.sample(pieces, len(pieces))

    i = 0
    while i < len(pieces):
        if get_type(pieces[i]["uri"]) == "track":
            run = []
            while i < len(pieces) and get_type(pieces[i]["uri"]) == "track":
                run.append(pieces[i]["uri"])
                i += 1
            sp.start_playback(device_id=device_id, uris=run)
        else:
            _start_piece(sp, device_id, pieces[i])
            i += 1

        await asyncio.sleep(1)
        _enrich_current_track_info(sp, current_track_info)

        if i < len(pieces):
            await _wait_until_stopped(sp, poll_delay)


def resolve_device_id(sp, device_name: str | None, fallback_id: str | None) -> str | None:
    """Find the Connect device to play on.

    A receiver such as Soloist gets its id when it is paired, so looking it up
    by name survives a re-pair. Falls back to the configured id when the name
    is not set or the device is not listed.
    """
    if device_name:
        try:
            for d in sp.devices().get("devices", []):
                if d.get("name") == device_name:
                    return d["id"]
            logger.warning(f"Device '{device_name}' not listed, using device_id")
        except Exception as e:
            logger.error(f"Could not list devices: {e}")
    return fallback_id


async def _handle_request(
    req: "PlayRequest", sp, device, current_track_info, poll_delay
):
    try:
        device_id = resolve_device_id(sp, *device)
        if req.autoplay and req.pieces:
            logger.info(f"Autoplay {len(req.pieces)} pieces from {req.source}")
            current_track_info.clear()
            current_track_info.update(req.pieces[0])
            await _play_sequence(
                req.pieces, req.shuffle, sp, device_id, current_track_info, poll_delay
            )
        else:
            piece = req.track_info
            if not piece:
                return
            logger.info(f"Processing request from {req.source}: {piece.get('name')}")
            current_track_info.clear()
            current_track_info.update(piece)
            _start_piece(sp, device_id, piece)
            await asyncio.sleep(1)
            _enrich_current_track_info(sp, current_track_info)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(f"Error playing track: {e}")


async def player_worker(
    queue: asyncio.Queue, sp, device, current_track_info: dict, poll_delay: float
):
    logger.info("Player worker started")
    current = None
    while True:
        req: PlayRequest = await queue.get()

        # A new request supersedes anything in flight (e.g. an autoplay
        # sequence still chaining pieces): cancel it and take over.
        if current and not current.done():
            current.cancel()
            try:
                await current
            except asyncio.CancelledError:
                pass

        current = asyncio.create_task(
            _handle_request(req, sp, device, current_track_info, poll_delay)
        )
        queue.task_done()


def _publish_last_tag(tag_id: str, known: bool):
    """Expose the last read tag to the config page (app.config_server)."""
    try:
        tmp = LAST_TAG_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"tag_id": tag_id, "known": known, "timestamp": time.time()}, f)
        os.replace(tmp, LAST_TAG_FILE)
    except OSError as e:
        logger.warning(f"Could not write {LAST_TAG_FILE}: {e}")


def _reload_tags(conf_path: str, tags: dict, last_mtime: float) -> float:
    """Reload the tags section in place when conf.json changes on disk."""
    try:
        mtime = os.stat(conf_path).st_mtime
        if mtime == last_mtime:
            return last_mtime
        with open(conf_path, "rb") as f:
            new_tags = json.load(f).get("tags", {})
        tags.clear()
        tags.update(new_tags)
        logger.info(f"Reloaded {len(tags)} tags from {conf_path}")
        return mtime
    except (OSError, ValueError) as e:
        logger.warning(f"Could not reload tags from {conf_path}: {e}")
        return last_mtime


async def nfc_worker(
    queue: asyncio.Queue, pn532, tags, conf, track_manager: TrackManager, conf_path
):
    from app.nfc import Status

    logger.info("NFC worker started")
    prev_tag = None
    published_tag = None
    conf_mtime = os.stat(conf_path).st_mtime

    await pn532.ainit()
    devId = await pn532.reset_device()
    logger.info(f"Initilized PN532 {devId}")

    nStat = 10
    stats = [0] * nStat
    i = 0

    while True:
        status, response = await pn532.read_passive_target(timeout=1)
        stats[i] = status > Status.TIMEOUT
        i = (i + 1) % nStat
        if sum(stats) > nStat * 0.75:
            await pn532.reset_device()
            continue

        if status == Status.OK:
            tag_id = response.hex()
            conf_mtime = _reload_tags(conf_path, tags, conf_mtime)
            tag = tags.get(tag_id)
            if tag_id != published_tag:
                _publish_last_tag(tag_id, tag is not None)
                published_tag = tag_id
            if tag and tag_id != prev_tag:
                plan = track_manager.prepare(tag_id, tag, conf.get("general", {}))
                if plan:
                    await queue.put(PlayRequest("nfc", plan))
                prev_tag = tag_id

            if tag is None:
                logger.warning(f"Unrecognized tag: {tag_id}")
        else:
            prev_tag = None
            published_tag = None

        delay = conf["sound"].get("polling_delay_secs", 1.0)
        await asyncio.sleep(delay)


async def async_main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--conf", type=str, required=True, help="JSON configuration file"
    )
    parser.add_argument(
        "--secrets", type=str, required=True, help="JSON secrets configuration file"
    )
    parser.add_argument("--cache", type=str, required=True, help="authentication cache")

    try:
        args = parser.parse_args()
    except Exception as ex:
        logger.error("Argument parsing failed!")
        raise ex

    try:
        with open(args.conf, "rb") as f:
            conf = json.load(f)

        with open(args.secrets, "rb") as f:
            secrets = json.load(f)
    except Exception as ex:
        logging.error("Invalid configuration file!")
        raise ex

    secrets = secrets["secrets"]
    # (device_name, device_id): the name wins when the device is listed.
    device = (secrets.get("device_name"), secrets.get("device_id"))
    if not any(device):
        raise ValueError("secrets.json needs device_name or device_id")
    scope = "user-read-playback-state,user-modify-playback-state"
    sp = spotipy.Spotify(
        auth_manager=SpotifyOAuth(
            client_id=secrets["client_id"],
            client_secret=secrets["client_secret"],
            scope=scope,
            open_browser=False,
            redirect_uri="http://127.0.0.1:8888/callback",  # must be the same one configured in the spotify app.
            cache_path=args.cache,
        )
    )

    tags = conf["tags"]

    queue = asyncio.Queue()

    current_track_info = {}

    track_manager = TrackManager()

    poll_delay = conf.get("sound", {}).get("polling_delay_secs", 1.0)

    tasks = [
        asyncio.create_task(
            player_worker(queue, sp, device, current_track_info, poll_delay)
        ),
    ]

    if conf.get("general", {}).get("use_rfid_control", True):
        from app.nfc import PN532

        port = conf.get("general").get("nfc_serial_port", "/dev/ttyAMA0")

        pn532 = PN532(port=port)
        tasks.append(
            asyncio.create_task(nfc_worker(queue, pn532, tags, conf, track_manager, args.conf))
        )

    if conf.get("general", {}).get("use_touchscreen_control", False):
        tasks.append(
            asyncio.create_task(run_server(queue, conf, PlayRequest, sp, track_manager))
        )

    await asyncio.gather(*tasks)


def main():
    asyncio.run(async_main())


if __name__ == "__main__":
    main()
